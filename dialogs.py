# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from typing import List, Optional

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QFontMetrics, QIcon
from qgis.PyQt.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QLayout,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpinBox,
    QTabWidget,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QInputDialog,
)
from qgis.core import Qgis, QgsMapLayer, QgsMessageLog, QgsProject, QgsProviderRegistry, QgsVectorLayer

from .api_client import ApiError, GeoIdApiClient
from .settings import GeoIdSettings


OUTPUT_FILE_FORMATS = [
    ("GeoPackage (*.gpkg)", "GPKG", ".gpkg"),
    ("GeoJSON (*.geojson)", "GeoJSON", ".geojson"),
    ("ESRI Shapefile (*.shp)", "ESRI Shapefile", ".shp"),
    ("FlatGeobuf (*.fgb)", "FlatGeobuf", ".fgb"),
    ("KML (*.kml)", "KML", ".kml"),
    ("GML (*.gml)", "GML", ".gml"),
]
OUTPUT_FILTER = ";;".join(item[0] for item in OUTPUT_FILE_FORMATS)


_HEADER_AWARE_EXTENSIONS = {".csv", ".psv", ".xlsx", ".xls", ".ods"}


def _header_open_option(path: str, first_row_is_header: bool):
    """Return the OGR HEADERS open option for formats which support one."""
    ext = os.path.splitext(path)[1].lower()
    if ext in {".csv", ".psv"}:
        return "HEADERS", "YES" if first_row_is_header else "NO"
    if ext in {".xlsx", ".ods"}:
        return "HEADERS", "FORCE" if first_row_is_header else "DISABLE"
    return None


def _header_config_option(path: str, first_row_is_header: bool):
    """Return a GDAL config fallback, including legacy XLS support."""
    ext = os.path.splitext(path)[1].lower()
    value = "FORCE" if first_row_is_header else "DISABLE"
    names = {
        ".xlsx": "OGR_XLSX_HEADERS",
        ".xls": "OGR_XLS_HEADERS",
        ".ods": "OGR_ODS_HEADERS",
    }
    name = names.get(ext)
    return (name, value) if name else None


@contextmanager
def _temporary_gdal_config(name: Optional[str], value: Optional[str]):
    """Temporarily apply a GDAL configuration option while a layer is opened."""
    if not name or value is None:
        yield
        return
    try:
        from osgeo import gdal
    except Exception:
        # Modern GDAL/QGIS can still use the per-layer open option below.
        yield
        return

    previous = gdal.GetConfigOption(name)
    gdal.SetConfigOption(name, value)
    try:
        yield
    finally:
        gdal.SetConfigOption(name, previous)


def _uri_with_header_option(uri: str, path: str, first_row_is_header: bool) -> str:
    option = _header_open_option(path, first_row_is_header)
    if not option:
        return uri
    name, value = option
    # The URI comes from QGIS/GDAL and normally contains no HEADERS option.
    # Remove one defensively before appending the explicit user choice.
    uri = re.sub(r"\|option:HEADERS=[^|]+", "", str(uri), flags=re.IGNORECASE)
    return f"{uri}|option:{name}={value}"


_UUID_CANONICAL_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)
_UUID_FRAGMENT_RE = re.compile(r"^[0-9A-Fa-f-]+$")


def _split_geoid_text(text: str) -> List[str]:
    """Split pasted/text-file GeoIDs while repairing line-wrapped UUIDs.

    Copying a UUID from a wrapped table/PDF/web view can put real whitespace
    inside the identifier.  We only join adjacent whitespace-separated pieces
    when their concatenation becomes a canonical UUID, so normal lists of
    complete UUIDs remain separate.
    """
    if not text:
        return []

    cleaned = (
        str(text)
        .replace("\u200b", "")
        .replace("\ufeff", "")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    groups = re.split(r"[,;]+", cleaned)
    values: List[str] = []

    for group in groups:
        tokens = [token for token in re.split(r"\s+", group.strip()) if token]
        buffer = ""
        for token in tokens:
            if _UUID_CANONICAL_RE.fullmatch(token):
                if buffer:
                    values.append(buffer)
                    buffer = ""
                values.append(token)
                continue

            if _UUID_FRAGMENT_RE.fullmatch(token):
                candidate = buffer + token
                if len(candidate) <= 36:
                    buffer = candidate
                    if _UUID_CANONICAL_RE.fullmatch(buffer):
                        values.append(buffer)
                        buffer = ""
                    continue

            if buffer:
                values.append(buffer)
                buffer = ""
            values.append(token)

        if buffer:
            values.append(buffer)

    return values


def _normalize_geoid_paste(text: str) -> str:
    return "\n".join(_split_geoid_text(text))


class GeoIdPasteEdit(QTextEdit):
    """Paste box which keeps UUIDs readable and repairs clipboard line wraps."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)

    def insertFromMimeData(self, source):
        if source is not None and source.hasText():
            self.textCursor().insertText(_normalize_geoid_paste(source.text()))
            return
        super().insertFromMimeData(source)


class ProgressDialog(QDialog):
    cancelled = pyqtSignal()

    def __init__(self, title: str, parent=None, icon: Optional[QIcon] = None):
        super().__init__(parent)
        self.setWindowTitle(title)
        if icon:
            self.setWindowIcon(icon)
        self.setModal(False)
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        self.status_label = QLabel("Preparing…")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        layout.addWidget(self.progress_bar)

        self.details = QTextBrowser()
        self.details.setReadOnly(True)
        self.details.setMinimumHeight(170)
        self.details.setVisible(False)
        layout.addWidget(self.details)

        row = QHBoxLayout()
        self.details_button = QPushButton("▸ Show details")
        self.details_button.clicked.connect(self._toggle_details)
        row.addWidget(self.details_button)
        row.addStretch()
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self._cancel)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)

    def _toggle_details(self):
        visible = not self.details.isVisible()
        self.details.setVisible(visible)
        self.details_button.setText("▾ Hide details" if visible else "▸ Show details")
        self.adjustSize()

    def _cancel(self):
        self.cancel_button.setEnabled(False)
        self.status_label.setText("Cancelling…")
        self.cancelled.emit()

    def set_progress(self, current: int, total: int, message: str):
        self.status_label.setText(message)
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(max(0, min(current, total)))
        else:
            self.progress_bar.setRange(0, 0)

    def append_detail(self, text: str):
        if text:
            self.details.append(str(text).replace("\n", "<br>"))

    def complete(self, message: str):
        self.cancel_button.setEnabled(False)
        self.status_label.setText(message)
        if self.progress_bar.maximum() > 0:
            self.progress_bar.setValue(self.progress_bar.maximum())


class SettingsDialog(QDialog):
    def __init__(self, settings: GeoIdSettings, parent=None, icon: Optional[QIcon] = None):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("GeoID settings")
        if icon:
            self.setWindowIcon(icon)
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.base_url = QLineEdit(settings.base_url)
        self.base_url.setPlaceholderText("https://data.apps.fao.org/geoid")
        self.base_url.setReadOnly(False)
        self.base_url.setToolTip("Defaults to the FAO GeoID production service. Change only for a compatible GeoID deployment.")
        form.addRow("GeoID server:", self.base_url)

        self.registration_path = QLineEdit("/items/bulk")
        self.registration_path.setReadOnly(True)
        self.registration_path.setToolTip("Route is fixed by the production GeoID API contract.")
        form.addRow("Bulk mint route:", self.registration_path)

        self.batch_size = QSpinBox()
        self.batch_size.setRange(1, 4000)
        self.batch_size.setValue(settings.batch_size)
        self.batch_size.setToolTip("Number of geometries sent per bulk registration request.")
        form.addRow("Registration batch size:", self.batch_size)

        self.resolve_path = QLineEdit("/bulk_resolve")
        self.resolve_path.setReadOnly(True)
        self.resolve_path.setToolTip("Route is fixed by the production GeoID API contract.")
        form.addRow("Bulk resolve route:", self.resolve_path)

        self.resolve_batch_size = QSpinBox()
        self.resolve_batch_size.setRange(1, 4000)
        self.resolve_batch_size.setValue(settings.resolve_batch_size)
        self.resolve_batch_size.setToolTip("GeoIDs per POST /bulk_resolve request. Production API maximum: 4,000.")
        form.addRow("Resolve batch size:", self.resolve_batch_size)

        self.auth_cfg = QLineEdit(settings.auth_cfg)
        self.auth_cfg.setPlaceholderText("Optional QGIS authentication configuration ID")
        self.auth_cfg.setToolTip(
            "Production /items/bulk and /bulk_resolve are public and require no authentication. "
            "Leave blank unless using a compatible private deployment configured through QGIS authentication."
        )
        form.addRow("QGIS auth config ID:", self.auth_cfg)

        layout.addLayout(form)

        note = QLabel(
            "<b>Production default:</b> https://data.apps.fao.org/geoid. "
            "The plugin uses QGIS networking, so normal QGIS proxy/SSL settings are respected."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #555;")
        layout.addWidget(note)

        test_row = QHBoxLayout()
        self.test_button = QPushButton("Test service")
        self.test_button.clicked.connect(self._test_connection)
        test_row.addWidget(self.test_button)
        test_row.addStretch()
        layout.addLayout(test_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> GeoIdSettings:
        return GeoIdSettings(
            base_url=self.base_url.text().strip().rstrip("/"),
            registration_path="/items/bulk",
            batch_size=self.batch_size.value(),
            resolve_path="/bulk_resolve",
            resolve_batch_size=self.resolve_batch_size.value(),
            auth_cfg=self.auth_cfg.text().strip(),
        )

    def accept(self):
        values = self.values()
        if not values.base_url.lower().startswith(("http://", "https://")):
            QMessageBox.warning(self, "Invalid server URL", "Enter a valid HTTP or HTTPS GeoID server URL.")
            return
        values.save()
        self.settings = values
        super().accept()

    def _test_connection(self):
        values = self.values()
        if not values.base_url:
            QMessageBox.warning(self, "GeoID", "Enter a GeoID server URL first.")
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            client = GeoIdApiClient(
                base_url=values.base_url,
                auth_cfg=values.auth_cfg,
            )
            probe = client.probe()
        except ApiError as exc:
            if exc.kind == "connectivity":
                QMessageBox.critical(
                    self,
                    "Connectivity error",
                    "QGIS could not connect to the GeoID service.\n\n"
                    "Check the server URL, internet connection, QGIS proxy settings and firewall/port 443.\n\n"
                    f"Details: {exc}",
                )
            elif exc.kind == "auth":
                QMessageBox.warning(self, "Authentication required", str(exc))
            else:
                QMessageBox.critical(self, "GeoID service error", str(exc))
            return
        finally:
            QApplication.restoreOverrideCursor()

        status = probe.get("status")
        detail = (
            "The production GeoID resolver is reachable.\n\n"
            "The connectivity test uses the documented GET /{geoid} resolver with a nil UUID; "
            "it does not create or modify any GeoID records.\n\n"
            f"HTTP response: {status}"
        )
        QMessageBox.information(self, "GeoID service reachable", detail)


class GeoIdDialog(QDialog):
    register_requested = pyqtSignal()
    import_requested = pyqtSignal()

    def __init__(self, iface, parent=None, icon: Optional[QIcon] = None):
        super().__init__(parent)
        self.iface = iface
        self.icon = icon or QIcon()
        self.extra_layers: List[QgsVectorLayer] = []
        self.import_file_layer: Optional[QgsVectorLayer] = None
        self.import_file_layer_path = ""
        self.import_file_layer_header: Optional[bool] = None
        self._selected_output_filter = OUTPUT_FILE_FORMATS[0][0]
        self.setWindowTitle("GeoID")
        if icon:
            self.setWindowIcon(icon)

        # Inherit QGIS/Qt's application font and derive layout dimensions from
        # its metrics.  This keeps the plugin native-looking while allowing the
        # whole dialog to scale with QGIS font preferences and OS/DPI scaling.
        self.setFont(QApplication.font())
        metrics = QFontMetrics(self.font())
        self._font_height = max(1, metrics.height())
        self._ui_margin = max(4, round(self._font_height * 0.55))
        self._ui_spacing = max(3, round(self._font_height * 0.40))
        self._ui_compact_spacing = max(2, round(self._font_height * 0.20))
        self._control_height = max(22, round(self._font_height * 1.80))
        self._choice_height = max(18, round(self._font_height * 1.45))
        self._text_area_height = max(72, round(self._font_height * 6.0))

        # Keep the main window compact.  The child widgets below are explicitly
        # allowed to shrink, so the layout does not force the dialog back to a
        # wide size just because a layer name, path or checkbox label is long.
        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(
            self._ui_margin, self._ui_margin, self._ui_margin, self._ui_margin
        )
        root.setSpacing(self._ui_spacing)
        subtitle_text = "Register and resolve GeoIDs with the FAO GeoID service."

        # Match the Whisp plugin's header layout: a vertical title/description
        # block on the left, a stretch, and the logo on the right.  The logo
        # label has no fixed width, so it only consumes the space of the pixmap.
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(self._ui_spacing)

        text_layout = QVBoxLayout()
        text_layout.setSpacing(self._ui_compact_spacing)
        title_label = QLabel("GeoID")
        title_font = title_label.font()
        title_font.setPointSize(title_font.pointSize() * 2)
        title_font.setBold(True)
        title_label.setFont(title_font)

        subtitle_label = QLabel(subtitle_text)
        subtitle_label.setWordWrap(True)
        subtitle_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        text_layout.addWidget(title_label)
        text_layout.addWidget(subtitle_label)
        header_layout.addLayout(text_layout)

        header_layout.addStretch()

        icon_label = QLabel()
        if not self.icon.isNull():
            # Scale the logo from the current application font rather than a
            # fixed pixel size.  At typical QGIS defaults this remains close to
            # the previous ~96 px appearance, but grows/shrinks with UI scale.
            logo_side = max(64, round(self._font_height * 6.8))
            icon_label.setPixmap(self.icon.pixmap(logo_side, logo_side))
        header_layout.addWidget(icon_label, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)

        root.addLayout(header_layout)
        root.addSpacing(self._ui_spacing)

        # Do not derive the dialog width from the subtitle.  Like Whisp, the
        # description is allowed to wrap naturally beside the logo.  Height is
        # font-metric driven so larger QGIS fonts receive proportionally more
        # vertical room without hard-coding a font size.
        self.setMinimumWidth(0)
        self.setMinimumHeight(max(480, round(self._font_height * 40)))

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_register_tab(), "Register GeoIDs")
        self.tabs.addTab(self._build_import_tab(), "Resolve GeoIDs")
        root.addWidget(self.tabs)

        bottom = QHBoxLayout()
        bottom.addStretch()

        self.register_button = QPushButton("Register GeoIDs")
        self.register_button.clicked.connect(self.register_requested.emit)
        bottom.addWidget(self.register_button)

        self.import_button = QPushButton("Import GeoIDs")
        self.import_button.clicked.connect(self.import_requested.emit)
        bottom.addWidget(self.import_button)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.reject)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)

        self.tabs.currentChanged.connect(self._sync_action_buttons)
        self._sync_action_buttons(self.tabs.currentIndex())
        self._apply_font_metric_control_heights()
        self.refresh_layers()

    def _build_register_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(
            self._ui_margin, self._ui_margin, self._ui_margin, self._ui_margin
        )
        layout.setSpacing(self._ui_spacing)

        group = QGroupBox("Input")
        form = QFormLayout(group)
        form.setHorizontalSpacing(self._ui_spacing)
        form.setVerticalSpacing(self._ui_spacing)
        layer_row = QHBoxLayout()
        self.register_layer_combo = QComboBox()
        self.register_layer_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.register_layer_combo.setMinimumContentsLength(8)
        self.register_layer_combo.setMinimumWidth(80)
        self.register_layer_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.register_layer_combo.currentIndexChanged.connect(self._register_layer_changed)
        layer_row.addWidget(self.register_layer_combo, 1)
        browse = QPushButton("Browse…")
        browse.clicked.connect(lambda: self._browse_vector_layer(self.register_layer_combo))
        layer_row.addWidget(browse)
        form.addRow("Vector layer:", layer_row)

        features_box = QWidget()
        frow = QVBoxLayout(features_box)
        frow.setContentsMargins(0, 0, 0, 0)
        frow.setSpacing(self._ui_compact_spacing)
        self.all_features_radio = QRadioButton("All features")
        self.selected_features_radio = QRadioButton("Selected features only")
        self.all_features_radio.setChecked(True)
        frow.addWidget(self.all_features_radio)
        frow.addWidget(self.selected_features_radio)
        form.addRow("Features:", features_box)

        self.geoid_field = QLineEdit("geoid")
        self.geoid_field.setMaxLength(64)
        self.geoid_field.setMinimumWidth(80)
        self.geoid_field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        form.addRow("GeoID field:", self.geoid_field)

        self.overwrite_existing = QCheckBox("Overwrite existing GeoID values")
        self.overwrite_existing.setToolTip(
            "Overwrite non-empty values already present in the GeoID field."
        )
        form.addRow("", self.overwrite_existing)

        layout.addWidget(group)
        layout.addStretch()
        return w

    def _build_import_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(
            self._ui_margin, self._ui_margin, self._ui_margin, self._ui_margin
        )
        layout.setSpacing(self._ui_spacing)

        source = QGroupBox("GeoID source")
        sv = QVBoxLayout(source)
        sv.setSpacing(self._ui_spacing)
        self.paste_radio = QRadioButton("Paste GeoIDs")
        self.file_radio = QRadioButton("Read GeoIDs from a file")
        self.paste_radio.setChecked(True)
        self.source_group = QButtonGroup(self)
        self.source_group.addButton(self.paste_radio)
        self.source_group.addButton(self.file_radio)
        self.paste_radio.toggled.connect(self._sync_import_source_controls)
        self.file_radio.toggled.connect(self._sync_import_source_controls)
        sv.addWidget(self.paste_radio)

        self.geoid_text = GeoIdPasteEdit()
        self.geoid_text.setPlaceholderText("Paste one or more GeoIDs (one per line, or separated by spaces/commas).")
        self.geoid_text.setMinimumHeight(self._text_area_height)
        sv.addWidget(self.geoid_text)
        sv.addWidget(self.file_radio)

        file_row = QHBoxLayout()
        self.import_file_path = QLineEdit()
        self.import_file_path.setPlaceholderText("Choose a file containing GeoIDs")
        self.import_file_path.setMinimumWidth(80)
        self.import_file_path.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.import_file_path.editingFinished.connect(lambda: self._load_import_file_fields(False))
        file_row.addWidget(self.import_file_path, 1)
        self.import_file_browse = QPushButton("Browse…")
        self.import_file_browse.clicked.connect(self._browse_geoid_file)
        file_row.addWidget(self.import_file_browse)
        sv.addLayout(file_row)

        self.import_header_checkbox = QCheckBox("First row contains column names")
        self.import_header_checkbox.setChecked(True)
        self.import_header_checkbox.setToolTip(
            "Checked: the first row is treated as column names. "
            "Unchecked: the first row is treated as data."
        )
        self.import_header_checkbox.toggled.connect(self._import_header_changed)
        self.import_header_checkbox.setVisible(False)
        sv.addWidget(self.import_header_checkbox)

        field_row = QHBoxLayout()
        self.import_field_label = QLabel("GeoID field:")
        field_row.addWidget(self.import_field_label)
        self.import_field_combo = QComboBox()
        self.import_field_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.import_field_combo.setMinimumContentsLength(8)
        self.import_field_combo.setMinimumWidth(80)
        self.import_field_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        field_row.addWidget(self.import_field_combo, 1)
        sv.addLayout(field_row)
        layout.addWidget(source)

        output = QGroupBox("Output")
        ov = QVBoxLayout(output)
        ov.setSpacing(self._ui_spacing)
        self.temp_output_radio = QRadioButton("Create temporary layer")
        self.file_output_radio = QRadioButton("Save to file")
        self.temp_output_radio.setChecked(True)
        self.output_group = QButtonGroup(self)
        self.output_group.addButton(self.temp_output_radio)
        self.output_group.addButton(self.file_output_radio)
        self.temp_output_radio.toggled.connect(self._sync_output_controls)
        self.file_output_radio.toggled.connect(self._sync_output_controls)
        ov.addWidget(self.temp_output_radio)
        ov.addWidget(self.file_output_radio)

        output_row = QHBoxLayout()
        self.output_file_path = QLineEdit()
        self.output_file_path.setPlaceholderText("Choose output file")
        self.output_file_path.setMinimumWidth(80)
        self.output_file_path.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        output_row.addWidget(self.output_file_path, 1)
        self.output_file_browse = QPushButton("Browse…")
        self.output_file_browse.clicked.connect(self._browse_output_file)
        output_row.addWidget(self.output_file_browse)
        ov.addLayout(output_row)
        layout.addWidget(output)

        layout.addStretch()
        self._sync_import_source_controls()
        self._sync_output_controls()
        return w

    def _apply_font_metric_control_heights(self):
        """Keep controls proportional to the active QGIS application font."""
        for widget_type in (QPushButton, QLineEdit, QComboBox):
            for widget in self.findChildren(widget_type):
                widget.setMinimumHeight(self._control_height)

        for widget_type in (QRadioButton, QCheckBox):
            for widget in self.findChildren(widget_type):
                widget.setMinimumHeight(self._choice_height)

    def refresh_layers(self):
        current_reg = self.register_layer_combo.currentData()
        layers = [
            layer
            for layer in QgsProject.instance().mapLayers().values()
            if layer.type() == QgsMapLayer.LayerType.VectorLayer
        ]
        self._fill_layer_combo(self.register_layer_combo, layers, current_reg)

        active = self.iface.activeLayer()
        if active is not None and active.type() == QgsMapLayer.LayerType.VectorLayer:
            for i in range(self.register_layer_combo.count()):
                if self.register_layer_combo.itemData(i) == active:
                    self.register_layer_combo.setCurrentIndex(i)
                    break
        self._register_layer_changed()

    @staticmethod
    def _fill_layer_combo(combo: QComboBox, layers, preferred=None):
        combo.blockSignals(True)
        combo.clear()
        for layer in layers:
            combo.addItem(layer.name(), layer)
        if preferred:
            for i in range(combo.count()):
                if combo.itemData(i) == preferred:
                    combo.setCurrentIndex(i)
                    break
        combo.blockSignals(False)

    def _sync_action_buttons(self, index: int):
        is_register = index == 0
        self.register_button.setVisible(is_register)
        self.import_button.setVisible(not is_register)
        self.register_button.setDefault(is_register)
        self.import_button.setDefault(not is_register)

    def _register_layer_changed(self):
        layer = self.register_layer()
        if not layer:
            self.selected_features_radio.setText("Selected features only")
            return
        selected = layer.selectedFeatureCount()
        self.selected_features_radio.setText(f"Selected features only ({selected})")

    def _sync_import_source_controls(self):
        from_file = hasattr(self, "file_radio") and self.file_radio.isChecked()
        if hasattr(self, "geoid_text"):
            self.geoid_text.setEnabled(not from_file)
        for widget_name in ("import_file_path", "import_file_browse", "import_field_combo", "import_field_label"):
            widget = getattr(self, widget_name, None)
            if widget is not None:
                widget.setEnabled(from_file)
        if hasattr(self, "import_header_checkbox"):
            path = self.import_file_path.text().strip() if hasattr(self, "import_file_path") else ""
            header_applicable = self._is_header_aware_file(path)
            self.import_header_checkbox.setVisible(header_applicable)
            self.import_header_checkbox.setEnabled(from_file and header_applicable)

    def _sync_output_controls(self):
        to_file = hasattr(self, "file_output_radio") and self.file_output_radio.isChecked()
        for widget_name in ("output_file_path", "output_file_browse"):
            widget = getattr(self, widget_name, None)
            if widget is not None:
                widget.setEnabled(to_file)

    @staticmethod
    def _is_plain_text_geoid_file(path: str) -> bool:
        return os.path.splitext(path)[1].lower() in {".txt", ".list"}

    @staticmethod
    def _is_header_aware_file(path: str) -> bool:
        return os.path.splitext(path)[1].lower() in _HEADER_AWARE_EXTENSIONS

    def _import_header_changed(self, checked: bool):
        path = self.import_file_path.text().strip() if hasattr(self, "import_file_path") else ""
        if self.file_radio.isChecked() and path and self._is_header_aware_file(path):
            self._load_import_file_fields(False)

    def _make_import_layer(self, uri: str, name: str, provider_key: str, path: str) -> QgsVectorLayer:
        first_row_is_header = self.import_header_checkbox.isChecked() if self._is_header_aware_file(path) else True
        final_uri = _uri_with_header_option(uri, path, first_row_is_header)
        config = _header_config_option(path, first_row_is_header)
        config_name, config_value = config if config else (None, None)
        with _temporary_gdal_config(config_name, config_value):
            layer = QgsVectorLayer(final_uri, name, provider_key)
            if layer.isValid():
                # Force schema opening while any legacy GDAL config override is active.
                layer.fields()
            return layer

    def _browse_geoid_file(self):
        all_files_filter = "All files (*)"
        filters = ";;".join([
            "Text files (*.txt *.list)",
            "CSV files (*.csv)",
            "Excel files (*.xlsx *.xls)",
            all_files_filter,
        ])
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select file containing GeoIDs",
            self.import_file_path.text(),
            filters,
            all_files_filter,
        )
        if not path:
            return
        self.import_file_path.setText(path)
        self.file_radio.setChecked(True)
        self._sync_import_source_controls()
        self._load_import_file_fields(True)

    def _load_import_file_fields(self, show_errors: bool = False) -> bool:
        path = self.import_file_path.text().strip()
        self.import_field_combo.clear()
        self.import_file_layer = None
        self.import_file_layer_path = ""
        self.import_file_layer_header = None
        if hasattr(self, "import_header_checkbox"):
            header_applicable = self._is_header_aware_file(path)
            self.import_header_checkbox.setVisible(header_applicable)
            self.import_header_checkbox.setEnabled(self.file_radio.isChecked() and header_applicable)
        if not path:
            return False
        if not os.path.isfile(path):
            if show_errors:
                QMessageBox.warning(self, "GeoID", "The selected GeoID input file does not exist.")
            return False

        if self._is_plain_text_geoid_file(path):
            self.import_field_combo.addItem("Text file — automatic")
            self.import_field_combo.setEnabled(False)
            self.import_field_label.setEnabled(False)
            return True

        try:
            details = QgsProviderRegistry.instance().querySublayers(path)
        except Exception:
            details = []

        candidates = []
        for detail in details:
            try:
                candidate = self._make_import_layer(
                    detail.uri(),
                    detail.name() or os.path.basename(path),
                    detail.providerKey(),
                    path,
                )
                if candidate.isValid():
                    candidates.append((detail, candidate))
            except Exception as exc:
                QgsMessageLog.logMessage(
                    f"Skipping unreadable input sublayer '{detail.name()}': {exc}",
                    "GeoID",
                    Qgis.MessageLevel.Warning,
                )
                continue

        layer = None
        if len(candidates) == 1:
            layer = candidates[0][1]
        elif len(candidates) > 1:
            labels = [f"{d.name()} [{d.providerKey()}]" for d, _ in candidates]
            chosen, ok = QInputDialog.getItem(
                self,
                "Select data layer",
                "The file contains multiple layers. Choose the layer containing GeoIDs:",
                labels,
                0,
                False,
            )
            if not ok:
                return False
            layer = candidates[labels.index(chosen)][1]
        else:
            layer = self._make_import_layer(path, os.path.basename(path), "ogr", path)

        if not layer or not layer.isValid():
            if show_errors:
                QMessageBox.critical(
                    self,
                    "GeoID",
                    "The selected file could not be opened as a QGIS vector/table dataset. "
                    "For a plain list of GeoIDs, use a .txt file.",
                )
            return False

        self.import_file_layer = layer
        self.import_file_layer_path = path
        self.import_file_layer_header = (
            self.import_header_checkbox.isChecked() if self._is_header_aware_file(path) else None
        )
        for field in layer.fields():
            self.import_field_combo.addItem(field.name())
        idx = self.import_field_combo.findText("geoid", Qt.MatchFlag.MatchFixedString)
        if idx < 0:
            idx = self.import_field_combo.findText("GeoID", Qt.MatchFlag.MatchFixedString)
        if idx >= 0:
            self.import_field_combo.setCurrentIndex(idx)
        self.import_field_combo.setEnabled(True)
        self.import_field_label.setEnabled(True)
        return self.import_field_combo.count() > 0

    def _browse_vector_layer(self, target_combo: QComboBox):
        filters = QgsProviderRegistry.instance().fileVectorFilters()
        path, _ = QFileDialog.getOpenFileName(self, "Select vector dataset", "", filters)
        if not path:
            return
        try:
            details = QgsProviderRegistry.instance().querySublayers(path)
        except Exception:
            details = []

        layer = None
        vector_details = []
        for detail in details:
            try:
                # toLayer would also work, but constructing QgsVectorLayer keeps this
                # compatible with QGIS 3.28+ without provider GUI dependencies.
                candidate = QgsVectorLayer(detail.uri(), detail.name() or os.path.basename(path), detail.providerKey())
                if candidate.isValid():
                    vector_details.append((detail, candidate))
            except Exception as exc:
                QgsMessageLog.logMessage(
                    f"Skipping unreadable vector sublayer '{detail.name()}': {exc}",
                    "GeoID",
                    Qgis.MessageLevel.Warning,
                )
                continue

        if len(vector_details) == 1:
            layer = vector_details[0][1]
        elif len(vector_details) > 1:
            labels = [f"{d.name()} [{d.providerKey()}]" for d, _ in vector_details]
            chosen, ok = QInputDialog.getItem(self, "Select sublayer", "Dataset contains multiple vector layers:", labels, 0, False)
            if not ok:
                return
            layer = vector_details[labels.index(chosen)][1]
        else:
            layer = QgsVectorLayer(path, os.path.basename(path), "ogr")

        if not layer or not layer.isValid():
            QMessageBox.critical(self, "GeoID", "The selected dataset could not be loaded as a QGIS vector layer.")
            return

        # A browsed layer is added to the project so the resulting GeoID field is
        # immediately visible in QGIS and persists through the normal provider.
        QgsProject.instance().addMapLayer(layer)
        self.extra_layers.append(layer)
        self.refresh_layers()
        for i in range(target_combo.count()):
            if target_combo.itemData(i) == layer:
                target_combo.setCurrentIndex(i)
                break

    def _browse_output_file(self):
        path, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Save resolved GeoIDs",
            self.output_file_path.text(),
            OUTPUT_FILTER,
            self._selected_output_filter,
        )
        if not path:
            return
        self._selected_output_filter = selected_filter or self._selected_output_filter
        fmt = next((item for item in OUTPUT_FILE_FORMATS if item[0] == self._selected_output_filter), OUTPUT_FILE_FORMATS[0])
        extension = fmt[2]
        root, current_ext = os.path.splitext(path)
        known_exts = {item[2] for item in OUTPUT_FILE_FORMATS}
        if current_ext.lower() not in known_exts:
            path += extension
        elif current_ext.lower() != extension:
            path = root + extension
        self.output_file_path.setText(path)
        self.file_output_radio.setChecked(True)

    def output_file_spec(self):
        if not self.file_output_radio.isChecked():
            return None
        path = self.output_file_path.text().strip()
        if not path:
            return None
        ext = os.path.splitext(path)[1].lower()
        for filter_text, driver, extension in OUTPUT_FILE_FORMATS:
            if ext == extension:
                return path, driver, extension
        fmt = next((item for item in OUTPUT_FILE_FORMATS if item[0] == self._selected_output_filter), OUTPUT_FILE_FORMATS[0])
        return path + fmt[2], fmt[1], fmt[2]

    def register_layer(self) -> Optional[QgsVectorLayer]:
        return self.register_layer_combo.currentData()

    def registration_selected_only(self) -> bool:
        return self.selected_features_radio.isChecked()

    def geoid_field_name(self) -> str:
        return self.geoid_field.text().strip()

    def import_geoids(self) -> List[str]:
        raw: List[str] = []
        if self.paste_radio.isChecked():
            raw = _split_geoid_text(self.geoid_text.toPlainText())
        else:
            path = self.import_file_path.text().strip()
            if not path or not os.path.isfile(path):
                return []
            if self._is_plain_text_geoid_file(path):
                try:
                    text = open(path, "r", encoding="utf-8-sig", errors="replace").read()
                except Exception:
                    return []
                raw = _split_geoid_text(text)
            else:
                expected_header = (
                    self.import_header_checkbox.isChecked() if self._is_header_aware_file(path) else None
                )
                if (
                    self.import_file_layer is None
                    or self.import_file_layer_path != path
                    or self.import_file_layer_header != expected_header
                ):
                    if not self._load_import_file_fields(False):
                        return []
                layer = self.import_file_layer
                field = self.import_field_combo.currentText()
                if not layer or not layer.isValid() or not field:
                    return []
                for feature in layer.getFeatures():
                    try:
                        value = feature[field]
                    except Exception as exc:
                        QgsMessageLog.logMessage(
                            f"Could not read field '{field}' from feature {feature.id()}: {exc}",
                            "GeoID",
                            Qgis.MessageLevel.Warning,
                        )
                        continue
                    if value not in (None, ""):
                        raw.append(str(value).strip())

        self.last_import_raw_count = len([v for v in raw if str(v).strip()])
        seen = set()
        result = []
        for value in raw:
            value = str(value).strip()
            if value and value not in seen:
                seen.add(value)
                result.append(value)
        self.last_import_duplicate_count = max(0, self.last_import_raw_count - len(result))
        return result

