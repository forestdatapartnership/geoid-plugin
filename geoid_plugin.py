# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
import re
import uuid
from typing import Dict, Iterable, List, Optional, Tuple

from qgis.PyQt.QtCore import QObject, QThread, QVariant
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QApplication, QMessageBox
from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsJsonUtils,
    QgsMessageLog,
    QgsProject,
    QgsVectorDataProvider,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes,
)

from .dialogs import GeoIdDialog, ProgressDialog
from .geometry_utils import (
    PreparationIssue,
    classify_geojson_feature,
    prepare_features_for_registration,
)
from .settings import GeoIdSettings
from .workers import RegisterWorker, ResolveWorker


LOG_TAG = "GeoID"


class GeoIdPlugin(QObject):
    def __init__(self, iface):
        super().__init__()
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.icon = QIcon(os.path.join(self.plugin_dir, "icon.png"))
        self.action: Optional[QAction] = None
        self.dialog: Optional[GeoIdDialog] = None
        self.progress_dialog: Optional[ProgressDialog] = None
        self.thread: Optional[QThread] = None
        self.worker = None
        self._active_layer = None
        self._active_field_name = "geoid"
        self._active_was_editable = False
        self._prep_issues: List[PreparationIssue] = []
        self._skipped_existing = 0
        self._active_output_path: Optional[str] = None
        self._active_output_driver: Optional[str] = None
        self._active_output_extension: Optional[str] = None
        self._import_duplicate_count = 0
        self._import_requested_count = 0
        self._import_unique_count = 0

    # ---------- QGIS plugin lifecycle ----------
    def initGui(self):
        self.action = QAction(self.icon, "GeoID", self.iface.mainWindow())
        self.action.setToolTip("Register and resolve GeoIDs with the FAO GeoID service.")
        self.action.triggered.connect(self.run)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToVectorMenu("GeoID", self.action)

    def unload(self):
        self._cancel_active_worker()
        if self.action:
            self.iface.removeToolBarIcon(self.action)
            self.iface.removePluginVectorMenu("GeoID", self.action)
            self.action = None

    def run(self):
        if self.dialog is not None:
            try:
                self.dialog.refresh_layers()
                self.dialog.show()
                self.dialog.raise_()
                self.dialog.activateWindow()
                return
            except RuntimeError:
                self.dialog = None

        self.dialog = GeoIdDialog(self.iface, self.iface.mainWindow(), self.icon)
        self.dialog.register_requested.connect(self._start_registration)
        self.dialog.import_requested.connect(self._start_import)
        self.dialog.finished.connect(self._dialog_closed)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def _dialog_closed(self, _result):
        self.dialog = None

    # ---------- Registration workflow ----------
    def _start_registration(self):
        if not self.dialog:
            return
        layer = self.dialog.register_layer()
        if not layer or not layer.isValid():
            QMessageBox.warning(self.dialog, "GeoID", "Select a valid vector layer first.")
            return

        field_name = self.dialog.geoid_field_name()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", field_name or ""):
            QMessageBox.warning(
                self.dialog,
                "Invalid field name",
                "Use a simple attribute field name containing letters, numbers and underscores, starting with a letter or underscore.",
            )
            return

        source_crs = layer.crs()
        if not source_crs.isValid():
            QMessageBox.critical(
                self.dialog,
                "Missing CRS",
                "The selected layer has no valid CRS. Assign the correct source CRS before registering GeoIDs.",
            )
            return

        selected_only = self.dialog.registration_selected_only()
        if selected_only and layer.selectedFeatureCount() == 0:
            QMessageBox.warning(self.dialog, "GeoID", "No features are selected in the input layer.")
            return

        caps = layer.dataProvider().capabilities()
        existing_index = layer.fields().indexFromName(field_name)
        if existing_index < 0 and not (caps & QgsVectorDataProvider.Capability.AddAttributes):
            QMessageBox.critical(
                self.dialog,
                "Layer is not writable",
                f"The provider for '{layer.name()}' cannot add the '{field_name}' field. Save an editable copy and try again.",
            )
            return
        if not (caps & QgsVectorDataProvider.Capability.ChangeAttributeValues):
            QMessageBox.critical(
                self.dialog,
                "Layer is not writable",
                f"The provider for '{layer.name()}' cannot update attribute values. Save an editable copy and try again.",
            )
            return

        if existing_index >= 0 and layer.fields()[existing_index].type() != QVariant.String:
            QMessageBox.critical(
                self.dialog,
                "GeoID field has wrong type",
                f"The existing '{field_name}' field is not a text/string field. Choose another field name or convert the field to text.",
            )
            return

        warning_parts = []
        if source_crs.authid() != "EPSG:4326":
            warning_parts.append(
                f"The source CRS is {source_crs.authid()} — {source_crs.description()}.\n"
                "A copy of each geometry will be transformed to EPSG:4326 for registration. The source layer will not be reprojected."
            )
        try:
            wkb = layer.wkbType()
            if QgsWkbTypes.hasZ(wkb) or QgsWkbTypes.hasM(wkb):
                warning_parts.append(
                    "The layer contains Z and/or M dimensions. GeoID registration uses only X/Y; Z/M values will be removed from the API copy only."
                )
        except Exception as exc:
            self._log(f"Could not inspect layer geometry dimensions: {exc}", Qgis.MessageLevel.Warning)

        if warning_parts:
            answer = QMessageBox.warning(
                self.dialog,
                "GeoID geometry conversion",
                "\n\n".join(warning_parts) + "\n\nProceed?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        self._active_layer = layer
        self._active_field_name = field_name
        self._active_was_editable = layer.isEditable()
        self._prep_issues = []
        self._skipped_existing = 0

        self.progress_dialog = ProgressDialog("GeoID registration", self.iface.mainWindow(), self.icon)
        self.progress_dialog.status_label.setText("Validating and preparing geometries…")
        prep_cancel = {"value": False}
        self.progress_dialog.cancelled.connect(lambda: prep_cancel.__setitem__("value", True))
        self.progress_dialog.show()
        if self.dialog:
            self.dialog.setEnabled(False)
        QApplication.processEvents()

        try:
            feature_source = layer.selectedFeatures() if selected_only else layer.getFeatures()

            def progress(current, total):
                if self.progress_dialog:
                    self.progress_dialog.set_progress(current, total, f"Validating geometry {current} of {total}…")
                    QApplication.processEvents()

            existing_field = field_name if existing_index >= 0 else None
            prepared, issues, skipped_existing = prepare_features_for_registration(
                layer,
                feature_source,
                existing_geoid_field=existing_field,
                overwrite_existing=self.dialog.overwrite_existing.isChecked() if self.dialog else False,
                progress_callback=progress,
                cancel_check=lambda: prep_cancel["value"],
            )
            self._prep_issues = issues
            self._skipped_existing = skipped_existing
        except Exception as exc:
            self._finish_progress()
            self._log(f"Geometry preparation failed: {exc}", Qgis.MessageLevel.Critical)
            QMessageBox.critical(self.iface.mainWindow(), "GeoID preparation failed", str(exc))
            return

        if prep_cancel["value"]:
            self._finish_progress()
            return

        for issue in self._prep_issues:
            text = f"Feature {issue.fid}: {issue.message}"
            self.progress_dialog.append_detail(text)
            self._log(text, Qgis.MessageLevel.Warning)
        if self._skipped_existing:
            self.progress_dialog.append_detail(
                f"Skipped {self._skipped_existing} features because they already contain a GeoID and overwrite is disabled."
            )

        if not prepared:
            self._finish_progress()
            message = "No geometries are available to register."
            if self._prep_issues:
                message += f"\n\n{len(self._prep_issues)} feature(s) failed validation."
            if self._skipped_existing:
                message += f"\n\n{self._skipped_existing} feature(s) already had GeoIDs."
            QMessageBox.warning(self.iface.mainWindow(), "GeoID", message)
            return

        settings = GeoIdSettings.load()
        self.progress_dialog.set_progress(0, len(prepared), "Connecting to the GeoID service…")
        self._launch_worker(
            RegisterWorker(prepared, settings),
            self._registration_finished,
        )

    def _registration_finished(self, result: dict):
        if result.get("cancelled"):
            self._log("GeoID registration cancelled by user.", Qgis.MessageLevel.Info)
            self._finish_progress()
            return

        success_map: Dict[int, str] = dict(result.get("success") or result.get("partial_success") or {})
        api_errors: Dict[int, str] = dict(result.get("errors") or result.get("partial_errors") or {})

        apply_error = None
        pending_notice = False
        if success_map:
            try:
                pending_notice = self._apply_geoids_to_layer(
                    self._active_layer,
                    self._active_field_name,
                    success_map,
                    self._active_was_editable,
                )
            except Exception as exc:
                apply_error = str(exc)
                self._log(f"Could not write GeoIDs to layer: {exc}", Qgis.MessageLevel.Critical)

        if self.progress_dialog:
            for fid, message in api_errors.items():
                self.progress_dialog.append_detail(f"Feature {fid}: {message}")

        total_validation_errors = len(self._prep_issues)
        total_api_errors = len(api_errors)

        if result.get("error") or apply_error:
            error_text = apply_error or result.get("error")
            self._finish_progress()
            if success_map and not apply_error:
                QMessageBox.warning(
                    self.iface.mainWindow(),
                    "GeoID registration partially completed",
                    f"{len(success_map)} GeoID(s) were successfully written to the layer before the operation stopped.\n\n"
                    f"The remaining operation failed: {error_text}",
                )
            else:
                title = "Connectivity error" if result.get("error_kind") == "connectivity" else "GeoID registration failed"
                QMessageBox.critical(self.iface.mainWindow(), title, str(error_text))
            return

        self._finish_progress()
        lines = [f"GeoIDs registered and attached to {len(success_map)} feature(s)."]
        if self._skipped_existing:
            lines.append(f"{self._skipped_existing} feature(s) already had a GeoID and were skipped.")
        if total_validation_errors:
            lines.append(f"{total_validation_errors} feature(s) were skipped during geometry validation.")
        if total_api_errors:
            lines.append(f"{total_api_errors} feature(s) were rejected or returned no GeoID.")
        if pending_notice:
            lines.append("The source layer was already in edit mode, so the GeoID changes remain in the current edit session. Save layer edits to persist them.")
        QMessageBox.information(self.iface.mainWindow(), "GeoID registration complete", "\n\n".join(lines))

    def _apply_geoids_to_layer(self, layer: QgsVectorLayer, field_name: str, mapping: Dict[int, str], was_editable: bool) -> bool:
        if not layer or not layer.isValid():
            raise RuntimeError("The source layer is no longer available.")

        plugin_started_editing = False
        command_started = False
        try:
            if not layer.isEditable():
                if not layer.startEditing():
                    raise RuntimeError("QGIS could not start an edit session for the source layer.")
                plugin_started_editing = True

            layer.beginEditCommand("Attach GeoIDs")
            command_started = True

            idx = layer.fields().indexFromName(field_name)
            if idx < 0:
                if not layer.addAttribute(QgsField(field_name, QVariant.String, "", 64)):
                    raise RuntimeError(f"Could not add the '{field_name}' field to the source layer.")
                layer.updateFields()
                idx = layer.fields().indexFromName(field_name)
                if idx < 0:
                    raise RuntimeError(f"The '{field_name}' field was added but QGIS could not find it afterwards.")

            failures = []
            for count, (fid, geoid) in enumerate(mapping.items(), start=1):
                if not layer.changeAttributeValue(int(fid), idx, str(geoid)):
                    failures.append(fid)
                if count % 100 == 0:
                    QApplication.processEvents()

            if failures:
                raise RuntimeError(f"QGIS could not update {len(failures)} feature(s) in the source layer.")

            layer.endEditCommand()
            command_started = False

            if plugin_started_editing:
                if not layer.commitChanges():
                    errors = "; ".join(layer.commitErrors()) if hasattr(layer, "commitErrors") else "unknown commit error"
                    raise RuntimeError(f"Could not save GeoID values to the source layer: {errors}")
            layer.triggerRepaint()
            return was_editable

        except Exception:
            if command_started:
                try:
                    layer.destroyEditCommand()
                except Exception as cleanup_exc:
                    self._log(f"Could not destroy the active edit command during rollback: {cleanup_exc}", Qgis.MessageLevel.Warning)
            if plugin_started_editing and layer.isEditable():
                try:
                    layer.rollBack()
                except Exception as rollback_exc:
                    self._log(f"Could not roll back plugin-started edits after an error: {rollback_exc}", Qgis.MessageLevel.Warning)
            raise

    # ---------- Import / resolve workflow ----------
    def _start_import(self):
        if not self.dialog:
            return
        geoids = self.dialog.import_geoids()
        self._import_duplicate_count = int(getattr(self.dialog, "last_import_duplicate_count", 0))
        self._import_requested_count = int(getattr(self.dialog, "last_import_raw_count", len(geoids)))
        self._import_unique_count = len(geoids)
        if not geoids:
            QMessageBox.warning(self.dialog, "GeoID", "Enter or choose at least one GeoID to import.")
            return

        # ResolveRequest uses UUID-formatted strings and one malformed id rejects
        # the entire request with HTTP 422. Validate locally so the user sees
        # exactly which entries need correction before any network call is made.
        invalid_ids = []
        for value in geoids:
            try:
                uuid.UUID(str(value))
            except Exception:
                invalid_ids.append(str(value))
        if invalid_ids:
            preview = "\n".join(invalid_ids[:10])
            suffix = "" if len(invalid_ids) <= 10 else f"\n… and {len(invalid_ids) - 10} more"
            QMessageBox.warning(
                self.dialog,
                "Invalid GeoID input",
                f"{len(invalid_ids)} value(s) are not valid UUIDs. The GeoID /bulk_resolve endpoint "
                "rejects the whole batch when even one id is malformed.\n\n"
                f"Please correct these values before retrying:\n\n{preview}{suffix}",
            )
            return

        output_spec = self.dialog.output_file_spec()
        output_path = output_driver = output_extension = None
        if self.dialog.file_output_radio.isChecked():
            if not output_spec:
                QMessageBox.warning(self.dialog, "GeoID", "Choose an output file before importing GeoIDs.")
                return
            output_path, output_driver, output_extension = output_spec
            parent_dir = os.path.dirname(os.path.abspath(output_path))
            if not os.path.isdir(parent_dir):
                QMessageBox.warning(self.dialog, "GeoID", "The selected output folder does not exist.")
                return

            possible_paths = self._possible_output_paths(output_path, output_driver)
            normalized_paths = {os.path.normcase(os.path.abspath(path)) for path in possible_paths}
            for project_layer in QgsProject.instance().mapLayers().values():
                try:
                    source_path = project_layer.source().split("|")[0]
                    if source_path and os.path.normcase(os.path.abspath(source_path)) in normalized_paths:
                        QMessageBox.warning(
                            self.dialog,
                            "Output file is open in QGIS",
                            "One of the selected output files is currently loaded in this QGIS project.\n\n"
                            "Remove the layer(s) from QGIS or choose a different output file before overwriting it.",
                        )
                        return
                except Exception as exc:
                    self._log(f"Could not inspect an open layer source while checking output paths: {exc}", Qgis.MessageLevel.Warning)

            existing = [path for path in possible_paths if os.path.exists(path)]
            if existing:
                preview = "\n".join(existing[:6])
                suffix = "" if len(existing) <= 6 else f"\n… and {len(existing) - 6} more"
                answer = QMessageBox.warning(
                    self.dialog,
                    "Overwrite output?",
                    f"One or more possible output files already exist:\n\n{preview}{suffix}\n\n"
                    "Existing output files used by this import will be replaced. Continue?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return

        self._active_output_path = output_path
        self._active_output_driver = output_driver
        self._active_output_extension = output_extension

        self.progress_dialog = ProgressDialog("Import GeoIDs", self.iface.mainWindow(), self.icon)
        self.progress_dialog.set_progress(0, len(geoids), "Connecting to the GeoID service…")
        self.progress_dialog.show()
        if self.dialog:
            self.dialog.setEnabled(False)
        settings = GeoIdSettings.load()
        self._launch_worker(ResolveWorker(geoids, settings), self._import_finished)

    def _import_finished(self, result: dict):
        if result.get("cancelled"):
            self._finish_progress()
            return

        if result.get("error") and not result.get("features"):
            error_text = result.get("error")
            kind = result.get("error_kind")
            self._finish_progress()
            if kind == "connectivity":
                title = "Connectivity error"
            elif kind == "too_many":
                title = "GeoID batch limit"
            else:
                title = "GeoID import failed"
            QMessageBox.critical(self.iface.mainWindow(), title, str(error_text))
            return

        features = result.get("features") or []
        not_found = result.get("not_found") or []
        errors = result.get("errors") or {}

        if self.progress_dialog:
            for geoid in not_found:
                self.progress_dialog.append_detail(f"Not found: {geoid}")
            for geoid, message in errors.items():
                self.progress_dialog.append_detail(f"{geoid}: {message}")

        layers = []
        saved_paths: List[str] = []
        invalid_returned = 0
        try:
            if features:
                layers, invalid_returned = self._build_resolved_layers(features)
                if self._active_output_path and layers:
                    loaded_layers, saved_paths = self._save_layers_to_file(
                        layers,
                        self._active_output_path,
                        self._active_output_driver or "GPKG",
                    )
                    for layer in loaded_layers:
                        QgsProject.instance().addMapLayer(layer)
                else:
                    saved_paths = []
                    for layer in layers:
                        QgsProject.instance().addMapLayer(layer)
        except Exception as exc:
            self._finish_progress()
            self._log(f"Could not create output layers: {exc}", Qgis.MessageLevel.Critical)
            QMessageBox.critical(self.iface.mainWindow(), "GeoID output error", str(exc))
            return

        self._finish_progress()
        imported_count = max(0, len(features) - invalid_returned)
        lines = [
            f"Submitted {self._import_unique_count} unique GeoID(s) to the production bulk resolver.",
            f"Resolved {len(features)} GeoID(s); imported {imported_count} geometries into {len(layers)} QGIS layer(s).",
        ]
        if not_found:
            lines.append(f"{len(not_found)} GeoID(s) were not found in the production registry.")
            if not features:
                lines.append(
                    "No layer was created because none of the submitted GeoIDs exists in the production registry."
                )
        if self._import_duplicate_count:
            lines.append(f"{self._import_duplicate_count} duplicate input GeoID(s) were removed before submission.")
        if errors:
            lines.append(f"{len(errors)} GeoID(s) returned other errors.")
        if invalid_returned:
            lines.append(f"{invalid_returned} resolved response(s) had unsupported/invalid geometry and were skipped.")
        if result.get("error"):
            lines.append(f"The operation ended early after a service error: {result.get('error')}")
        if saved_paths:
            unique_paths = []
            for path in saved_paths:
                if path not in unique_paths:
                    unique_paths.append(path)
            if len(unique_paths) == 1:
                lines.append(f"Saved to: {unique_paths[0]}")
            else:
                lines.append("Saved to files:\n" + "\n".join(unique_paths))
        QMessageBox.information(self.iface.mainWindow(), "GeoID import complete", "\n\n".join(lines))

    def _build_resolved_layers(self, features: Iterable[dict]) -> Tuple[List[QgsVectorLayer], int]:
        groups: Dict[str, List[dict]] = {}
        invalid = 0
        for feature in features:
            try:
                geom_type = classify_geojson_feature(feature)
                groups.setdefault(geom_type, []).append(feature)
            except Exception as exc:
                invalid += 1
                self._log(f"Skipping invalid resolved feature: {exc}", Qgis.MessageLevel.Warning)

        layers: List[QgsVectorLayer] = []
        resolver_base_url = GeoIdSettings.load().base_url.rstrip("/")
        for geom_type, items in groups.items():
            layer_name = f"GeoID_{geom_type}"
            layer = QgsVectorLayer(f"{geom_type}?crs=EPSG:4326", layer_name, "memory")
            if not layer.isValid():
                raise RuntimeError(f"Could not create temporary {geom_type} layer.")

            provider = layer.dataProvider()
            provider.addAttributes(
                [
                    QgsField("geoid", QVariant.String, "", 64),
                    QgsField("uri", QVariant.String, "", 512),
                    QgsField("properties", QVariant.String, "", 0),
                ]
            )
            layer.updateFields()

            out_features = []
            for item in items:
                props = item.get("properties") if isinstance(item.get("properties"), dict) else {}
                geoid = str(props.get("geoid") or item.get("geoid") or item.get("id") or "")
                uri = str(props.get("uri") or item.get("uri") or "")
                geometry_obj = item.get("geometry")
                if not isinstance(geometry_obj, dict):
                    invalid += 1
                    self._log(f"Resolved GeoID {geoid or '<unknown>'} has null/invalid geometry.", Qgis.MessageLevel.Warning)
                    continue
                # Parse the returned GeoJSON through QgsJsonUtils rather than
                # QgsGeometry.fromJson(). The latter is not exposed in a number
                # of supported QGIS 3.x Python builds, while stringToFeatureList()
                # is available across the plugin's QGIS >= 3.28 support range.
                # Supplying a complete GeoJSON Feature also lets QGIS/OGR perform
                # the geometry parsing consistently for Point/MultiPoint/Polygon/
                # MultiPolygon.
                feature_json = json.dumps(
                    {
                        "type": "Feature",
                        "geometry": geometry_obj,
                        "properties": {},
                    },
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                parsed_features = QgsJsonUtils.stringToFeatureList(feature_json, QgsFields())
                if not parsed_features:
                    invalid += 1
                    self._log(
                        f"QGIS could not parse GeoJSON for resolved GeoID {geoid or '<unknown>'}.",
                        Qgis.MessageLevel.Warning,
                    )
                    continue
                geometry = parsed_features[0].geometry()
                if geometry.isNull() or geometry.isEmpty():
                    invalid += 1
                    self._log(f"QGIS could not parse geometry for resolved GeoID {geoid or '<unknown>'}.", Qgis.MessageLevel.Warning)
                    continue
                out = QgsFeature(layer.fields())
                out.setGeometry(geometry)
                safe_props = dict(props)
                safe_props.pop("geoid", None)
                # FeatureModel has no top-level `uri`; construct the durable resolver
                # URI from the documented /{geoid} route when it is absent.
                if not uri and geoid:
                    uri = f"{resolver_base_url}/{geoid}"
                out.setAttributes([geoid, uri, json.dumps(safe_props, ensure_ascii=False, default=str)])
                out_features.append(out)

            if out_features:
                provider.addFeatures(out_features)
                layer.updateExtents()
                layers.append(layer)

        return layers, invalid

    @staticmethod
    def _layer_suffix(layer: QgsVectorLayer) -> str:
        name = layer.name().lower()
        for suffix in ("multipolygon", "polygon", "multipoint", "point"):
            if suffix in name:
                return suffix
        return re.sub(r"[^a-z0-9]+", "_", name).strip("_") or "layer"

    def _possible_output_paths(self, path: str, driver: str) -> List[str]:
        if driver == "GPKG":
            return [path]
        root, ext = os.path.splitext(path)
        candidates = [path]
        for suffix in ("point", "multipoint", "polygon", "multipolygon"):
            candidates.append(f"{root}_{suffix}{ext}")
        return candidates

    def _save_layers_to_file(
        self,
        layers: List[QgsVectorLayer],
        path: str,
        driver: str,
    ) -> Tuple[List[QgsVectorLayer], List[str]]:
        if not layers:
            return [], []

        loaded: List[QgsVectorLayer] = []
        saved_paths: List[str] = []
        multi_file = driver != "GPKG" and len(layers) > 1
        root, ext = os.path.splitext(path)

        for index, layer in enumerate(layers):
            if driver == "GPKG":
                target_path = path
            elif multi_file:
                target_path = f"{root}_{self._layer_suffix(layer)}{ext}"
            else:
                target_path = path

            options = QgsVectorFileWriter.SaveVectorOptions()
            options.driverName = driver
            options.fileEncoding = "UTF-8"
            options.layerName = layer.name()
            if driver == "GPKG":
                options.actionOnExistingFile = (
                    QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
                    if index == 0
                    else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
                )
            else:
                options.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile

            result = QgsVectorFileWriter.writeAsVectorFormatV3(
                layer,
                target_path,
                QgsProject.instance().transformContext(),
                options,
            )
            if isinstance(result, tuple):
                code = result[0]
                message = result[1] if len(result) > 1 else ""
            else:
                code = result
                message = ""
            if code != QgsVectorFileWriter.WriterError.NoError:
                raise RuntimeError(
                    f"Could not write layer '{layer.name()}' as {driver}: {message}"
                )

            if driver == "GPKG":
                source = f"{target_path}|layername={layer.name()}"
            else:
                source = target_path
            saved = QgsVectorLayer(source, layer.name(), "ogr")
            if not saved.isValid():
                raise RuntimeError(
                    f"Layer '{layer.name()}' was written but could not be reopened from '{target_path}'."
                )
            loaded.append(saved)
            saved_paths.append(target_path)

        return loaded, saved_paths

    # ---------- Thread/progress utilities ----------
    def _launch_worker(self, worker, finished_callback):
        self.worker = worker
        self.thread = QThread(self.iface.mainWindow())
        worker.moveToThread(self.thread)
        self.thread.started.connect(worker.run)
        worker.progress.connect(self._worker_progress)
        worker.detail.connect(self._worker_detail)
        worker.finished.connect(finished_callback)
        worker.finished.connect(self.thread.quit)
        worker.finished.connect(worker.deleteLater)
        self.thread.finished.connect(self._thread_finished)
        if self.progress_dialog:
            # Call cancel directly from the GUI thread. A queued slot on the worker
            # thread would not run while worker.run() is inside a blocking network
            # request. QgsFeedback.cancel() is specifically intended to abort the
            # active blocking request.
            self.progress_dialog.cancelled.connect(lambda: worker.cancel())
        self.thread.start()

    def _worker_progress(self, current: int, total: int, message: str):
        if self.progress_dialog:
            self.progress_dialog.set_progress(current, total, message)

    def _worker_detail(self, text: str):
        self._log(text, Qgis.MessageLevel.Info)
        if self.progress_dialog:
            self.progress_dialog.append_detail(text)

    def _thread_finished(self):
        thread = self.thread
        self.thread = None
        self.worker = None
        if thread:
            thread.deleteLater()

    def _cancel_active_worker(self):
        if self.worker:
            try:
                self.worker.cancel()
            except Exception as exc:
                self._log(f"Could not cancel the active GeoID worker cleanly: {exc}", Qgis.MessageLevel.Warning)
        if self.thread and self.thread.isRunning():
            try:
                self.thread.requestInterruption()
            except Exception as exc:
                self._log(f"Could not request interruption of the GeoID worker thread: {exc}", Qgis.MessageLevel.Warning)

    def _finish_progress(self):
        if self.progress_dialog:
            try:
                self.progress_dialog.close()
            except RuntimeError:
                pass
            self.progress_dialog = None
        if self.dialog:
            try:
                self.dialog.setEnabled(True)
                self.dialog.refresh_layers()
                self.dialog.show()
                self.dialog.raise_()
            except RuntimeError:
                pass

    @staticmethod
    def _log(message: str, level=Qgis.MessageLevel.Info):
        QgsMessageLog.logMessage(str(message), LOG_TAG, level)
