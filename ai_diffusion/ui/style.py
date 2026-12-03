from __future__ import annotations

from pathlib import Path
from typing import cast

from krita import Krita
from PyQt6.QtCore import QPoint, QRectF, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QCursor,
    QDesktopServices,
    QImage,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPalette,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..backend.client import filter_supported_styles, resolve_arch
from ..backend.resources import (
    Arch,
    ResourceId,
    ResourceKind,
    UpscalerName,
    search_paths,
)
from .upscale import _upscaler_order
from ..backend.server import Server
from ..files import File, FileFilter, FileFormat, FileSource
from ..localization import translate as _
from ..model.root import root
from ..settings import ServerMode, Setting, settings
from ..style import SamplerPresets, Style, Styles, StyleSettings, _comfy_samplers, scheduler_names
from . import theme
from .settings_widgets import (
    ComboBoxSetting,
    ExpanderButton,
    LineEditSetting,
    SettingsTab,
    SettingWidget,
    SettingWidgetBase,
    SliderSetting,
    SpinBoxSetting,
    SwitchSetting,
    TextSetting,
    WarningIcon,
)
from .switch import SwitchWidget
from .theme import SignalBlocker, add_header, icon
from .widget import create_framed_label


class _DragHandle(QLabel):
    drag_started = pyqtSignal(QPoint)
    drag_moved = pyqtSignal(QPoint)
    drag_finished = pyqtSignal(QPoint)

    def __init__(self, parent=None):
        super().__init__("⋯", parent)
        font = self.font()
        font.setPointSize(font.pointSize() + 1)
        font.setBold(True)
        self.setFont(font)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedWidth(16)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip(_("Drag to reorder"))

    def mousePressEvent(self, e: QMouseEvent):
        if e.button() == Qt.MouseButton.LeftButton:
            self.grabMouse()
            self.drag_started.emit(e.globalPosition().toPoint())
        e.accept()

    def mouseMoveEvent(self, e: QMouseEvent):
        self.drag_moved.emit(e.globalPosition().toPoint())
        e.accept()

    def mouseReleaseEvent(self, e: QMouseEvent):
        if e.button() == Qt.MouseButton.LeftButton:
            self.releaseMouse()
            self.drag_finished.emit(e.globalPosition().toPoint())
        e.accept()


class LoraThumbnail(QLabel):
    def paintEvent(self, a0):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), 4, 4)
        painter.setClipPath(path)
        painter.fillRect(self.rect(), self.palette().color(QPalette.ColorRole.Base))
        pixmap = self.pixmap()
        if not pixmap.isNull():
            painter.drawPixmap(self.rect(), pixmap, pixmap.rect())
        if not self.isEnabled():
            painter.fillRect(self.rect(), QColor(128, 128, 128, 160))


class LoraItem(QWidget):
    changed = pyqtSignal()
    removed = pyqtSignal(QWidget)

    def __init__(self, loras: FileFilter, parent=None):
        super().__init__(parent)
        self.setContentsMargins(0, 0, 0, 0)

        self._loras = loras
        self._current: File | None = None
        self._is_active = True
        self._style_arch = Arch.auto

        completer = QCompleter(self._loras)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)

        small_font = self.font()
        small_font.setPointSize(small_font.pointSize() - 1)

        grey_text = self.palette()
        grey_text.setColor(QPalette.ColorRole.WindowText, QColor(theme.grey))
        self._drag_handle = _DragHandle(parent=self)

        self._advanced_button = ExpanderButton(parent=self)
        self._advanced_button.toggled.connect(self._expand)

        self._select = QComboBox(self)
        self._select.setEditable(True)
        self._select.setModel(self._loras)
        self._select.setCompleter(completer)
        self._select.setMaxVisibleItems(20)
        self._select.setMinimumWidth(200)
        self._select.currentIndexChanged.connect(self._select_lora)
        self._warning_icon = WarningIcon(self)

        self._enabled = SwitchWidget(self)
        self._enabled.setChecked(True)
        self._enabled.toggled.connect(self._notify_changed)

        self._strength = QSpinBox(self)
        self._strength.setMinimum(-400)
        self._strength.setMaximum(400)
        self._strength.setSingleStep(5)
        self._strength.setValue(100)
        self._strength.setPrefix(_("Strength") + ": ")
        self._strength.setSuffix("%")
        self._strength.valueChanged.connect(self._notify_changed)

        self._drag_handle.drag_started.connect(self._start_drag)
        self._drag_handle.drag_moved.connect(self._move_drag)
        self._drag_handle.drag_finished.connect(self._end_drag)

        self._remove = QToolButton(self)
        self._remove.setIcon(icon("discard"))
        self._remove.clicked.connect(self.remove)

        self._thumbnail = LoraThumbnail(self)
        self._thumbnail.setFixedSize(56, 56)
        self._thumbnail.setToolTip(_("Right click to set a preview image"))
        self._thumbnail.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._thumbnail.customContextMenuRequested.connect(self._preview_menu)

        self._summary = QLabel(self)
        self._summary.setPalette(grey_text)
        self._summary.setTextFormat(Qt.TextFormat.PlainText)
        self._summary.setMinimumWidth(0)
        self._summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        strength_layout = QHBoxLayout()
        strength_layout.setContentsMargins(0, 0, 0, 0)
        strength_layout.addWidget(self._strength)
        strength_layout.addWidget(self._warning_icon)

        item_layout = QGridLayout()
        item_layout.setContentsMargins(0, 0, 0, 0)
        item_layout.addWidget(self._drag_handle, 0, 0, 2, 1)
        item_layout.addWidget(self._enabled, 0, 1)
        item_layout.addWidget(self._advanced_button, 1, 1)
        item_layout.addWidget(self._thumbnail, 0, 2, 2, 1)
        item_layout.addWidget(self._select, 0, 3)
        item_layout.addLayout(strength_layout, 0, 4)
        item_layout.addWidget(self._remove, 0, 5)
        item_layout.addWidget(self._summary, 1, 3, 1, 3)
        item_layout.setColumnStretch(3, 3)

        self._advanced = QWidget(self)
        self._advanced.setVisible(False)

        self._warning_text = QLabel(self._advanced)
        self._warning_text.setWordWrap(True)
        self._warning_text.setStyleSheet(f"color: {theme.yellow}; font-weight: bold;")
        self._warning_text.setVisible(False)

        trigger_label = QLabel(_("Trigger words"), parent=self._advanced)
        trigger_help = _("Optional text which is added to the prompt when the LoRA is used")
        self._trigger_edit = QLineEdit(parent=self._advanced)
        self._trigger_edit.setPlaceholderText(trigger_help)
        self._trigger_edit.textChanged.connect(self._set_triggers)

        trigger_layout = QVBoxLayout()
        trigger_layout.addWidget(trigger_label)
        trigger_layout.addWidget(self._trigger_edit)

        default_label = QLabel(_("Default Strength"), parent=self._advanced)
        default_frame, self._default_strength_value = create_framed_label("100%", self._advanced)
        self._default_strength_button = QPushButton(_("Set Default"), parent=self._advanced)
        self._default_strength_button.clicked.connect(self._set_default_strength)

        default_strength_frame_layout = QHBoxLayout()
        default_strength_frame_layout.setContentsMargins(0, 0, 0, 0)
        default_strength_frame_layout.addWidget(default_frame)
        default_strength_frame_layout.addWidget(self._default_strength_button)
        default_strength_layout = QVBoxLayout()
        default_strength_layout.addWidget(default_label)
        default_strength_layout.addLayout(default_strength_frame_layout)

        meta_layout = QHBoxLayout()
        meta_layout.addLayout(trigger_layout, 3)
        meta_layout.addLayout(default_strength_layout, 1)

        self._file_id_label = QLabel(parent=self._advanced)
        self._file_id_label.setFont(small_font)
        self._file_id_label.setPalette(grey_text)

        self._file_path_label = QLabel(parent=self._advanced)
        self._file_path_label.setFont(small_font)
        self._file_path_label.setPalette(grey_text)

        advanced_layout = QVBoxLayout()
        advanced_layout.setContentsMargins(3, 2, 0, 2)
        advanced_layout.addWidget(self._warning_text)
        advanced_layout.addLayout(meta_layout)
        advanced_layout.addWidget(self._file_id_label)
        advanced_layout.addWidget(self._file_path_label)

        line = QFrame(self)
        line.setObjectName("LeftIndent")
        line.setStyleSheet(f"#LeftIndent {{ color: {theme.line};  }}")
        line.setFrameShape(QFrame.Shape.VLine)
        line.setLineWidth(1)

        pad_layout = QHBoxLayout()
        pad_layout.setContentsMargins(7, 0, 34, 10)
        pad_layout.addWidget(line)
        pad_layout.addLayout(advanced_layout)
        self._advanced.setLayout(pad_layout)

        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(item_layout)
        layout.addWidget(self._advanced)
        self.setLayout(layout)

        root.files.loras.dataChanged.connect(self._update)
        self._update_preview()
        if self._loras.rowCount() > 0:
            self._select_lora()

    def resizeEvent(self, a0):
        super().resizeEvent(a0)
        self._update_summary()

    def _update_summary(self):
        text = ""
        if file := self._current:
            text = (
                f"{file.name} {file.version or ''}".strip()
                if file.civitai and file.civitai != "not-found"
                else file.id
            )
            if file.arch:
                text += f" | {file.arch.value}"
            if triggers := file.meta("lora_triggers", ""):
                text += "     " + _("Trigger words") + f": {triggers}"
        self._summary.setToolTip(text)
        self._summary.setText(
            self._summary.fontMetrics().elidedText(
                text, Qt.TextElideMode.ElideRight, self._summary.width()
            )
        )

    def _update_preview(self):
        path = root.files.loras.image_path(self._current) if self._current else None
        pixmap = QPixmap(str(path)) if path else QPixmap()
        if pixmap.isNull():
            pixmap = icon("puzzle-bg", dark=True).pixmap(56, 56)
        self._thumbnail.setPixmap(
            pixmap.scaled(
                56,
                56,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _preview_menu(self, position):
        if not self._current:
            return
        menu = QMenu(self)
        canvas = menu.addAction(_("Use current canvas"))
        assert canvas is not None
        canvas.setEnabled(root.active_model.document.is_valid)
        open_file = menu.addAction(_("Open file..."))
        action = menu.exec(self._thumbnail.mapToGlobal(position))
        try:
            if action == canvas:
                image = root.active_model.document.get_image().to_pixmap().toImage()
            elif action == open_file:
                filename, _filter = QFileDialog.getOpenFileName(
                    self, _("Select preview image"), "", "Images (*.png *.jpg *.jpeg *.webp *.bmp)"
                )
                if not filename:
                    return
                image = QImage(filename)
            else:
                return
            root.files.loras.set_image(self._current, image)
        except Exception as e:
            QMessageBox.warning(self, _("Preview image"), str(e))

    def _expand(self):
        self._advanced.setVisible(self._advanced_button.isChecked())

    def _start_drag(self, pos: QPoint):
        p = self.parent()
        if isinstance(p, LoraList):
            p.begin_drag(self, pos)

    def _move_drag(self, pos: QPoint):
        p = self.parent()
        if isinstance(p, LoraList):
            p.update_drag(pos)

    def _end_drag(self, pos: QPoint):
        p = self.parent()
        if isinstance(p, LoraList):
            p.end_drag(pos)

    def _notify_changed(self):
        self._update()
        self.changed.emit()

    def _update(self):
        enabled = self._enabled.isChecked()
        self._select.setEnabled(enabled)
        self._strength.setEnabled(enabled)
        self._thumbnail.setEnabled(enabled)
        self._update_summary()
        self._update_preview()
        if self._current:
            self._file_id_label.setText(f"ID: {self._current.id}")
            if FileSource.local in self._current.source and self._current.path:
                path = str(self._current.path)
                if len(path) > 80:
                    path = "..." + path[-80:]
                self._file_path_label.setText(_("Local file") + f": {path}")
                self._file_path_label.setVisible(True)
            else:
                self._file_path_label.setVisible(False)
            if strength := self._current.meta("lora_strength"):
                istrength = int(strength * 100)
                self._default_strength_value.setText(f"{istrength}%")
                self._default_strength_button.setEnabled(istrength != self._strength.value())
            else:
                self._default_strength_value.setText("100%")
                self._default_strength_button.setEnabled(self._strength.value() != 100)
            with SignalBlocker(self._trigger_edit):
                self._trigger_edit.setText(self._current.meta("lora_triggers", ""))
            self._show_lora_warnings(self._current)

    def _select_lora(self):
        id = self._select.currentData()
        file = root.files.loras.find(id)
        if file and file != self._current:
            self._current = file
            default_strength = int(file.meta("lora_strength", 1.0) * 100)
            if default_strength != self._strength.value():
                self._strength.setValue(default_strength)
            if trigger_words := file.meta("lora_triggers", ""):
                self._trigger_edit.setText(trigger_words)
            self._notify_changed()

    def _set_triggers(self):
        value = self._trigger_edit.text()
        if self._current and self._current.meta("lora_triggers") != value:
            root.files.loras.set_meta(self._current, "lora_triggers", value)

    def _set_default_strength(self):
        if self._current and self._current.meta("lora_strength") != self.strength:
            root.files.loras.set_meta(self._current, "lora_strength", self.strength)
            self._update()

    def remove(self):
        self.removed.emit(self)

    @property
    def strength(self):
        return self._strength.value() / 100

    @strength.setter
    def strength(self, value: float):
        value_int = int(value * 100)
        if value_int != self._strength.value():
            self._strength.setValue(value_int)

    @property
    def value(self):
        if self._current is None:
            return {"name": "", "strength": 1.0, "enabled": True}
        return {
            "name": self._current.id,
            "strength": self.strength,
            "enabled": self._enabled.isChecked(),
        }

    @value.setter
    def value(self, v: dict):
        new_value = root.files.loras.find(v["name"]) or File.remote(v["name"])
        ui_name = self._select.currentText()
        if (
            self._current is None
            or new_value.id != self._current.id
            or ui_name != new_value.display_name
        ):
            self._current = new_value
            index = self._select.findData(new_value.id)
            if index >= 0:
                self._select.setCurrentIndex(index)
            else:
                self._select.setEditText(self._current.display_name)
        self.strength = v["strength"]
        self._enabled.setChecked(v.get("enabled", True))
        self._update()

    @property
    def is_active(self):
        """False if item is kept alive for reuse but not displayed."""
        return self._is_active

    @is_active.setter
    def is_active(self, value: bool):
        self._is_active = value
        self.setVisible(value)  # isVisible() can be False depending on UI state, even if active

    def start_apply_filter(self):
        self._select.blockSignals(True)

    def apply_filter(self):
        # filter available items _without_ changing current selection
        if self._current and self._current.id != self._select.currentData():
            self._select.setEditText(self._current.display_name)
        self._select.blockSignals(False)

    def reset(self):
        self._current = None
        self.strength = 1.0
        self._enabled.setChecked(True)
        self._select.setCurrentIndex(0)
        if self._loras.rowCount() > 0:
            self._select_lora()

    def set_style_arch(self, arch: Arch):
        self._style_arch = arch
        if self._current:
            self._show_lora_warnings(self._current)

    def _show_lora_warnings(self, lora: File):
        warnings = []
        if (
            lora.arch is not None
            and lora.arch not in {Arch.auto, Arch.all}
            and self._style_arch not in {Arch.auto, Arch.all}
            and not Arch.is_compatible(lora.arch, self._style_arch)
        ):
            warnings.append(
                _(
                    "This LoRA is not compatible with the Style's Model Checkpoint, and will fail to apply. LoRA: {lora_arch} | Diffusion model: {style_arch}",
                    lora_arch=lora.arch.value,
                    style_arch=self._style_arch.value,
                )
            )
        if client := root.connection.client_if_connected:
            special_loras = [
                file
                for res, file in client.models.resources.items()
                if file is not None and res.startswith("lora-")
            ]
            file_ref = root.files.loras.find(lora.id)
            if file_ref is None or file_ref.source is FileSource.unavailable:
                warnings.append(_lora_not_installed_warning)
            elif lora.id in special_loras:
                warnings.append(_special_lora_warning)
        message = "\n".join(warnings)
        if message:
            self._warning_icon.show_message(message)
        else:
            self._warning_icon.hide()
        self._warning_text.setText(message)
        self._warning_text.setVisible(bool(message))


_lora_not_installed_warning = _("The LoRA file is not installed on the server.")
_special_lora_warning = _(
    "This LoRA is usually added automatically by a Sampler or Control Layer when needed.\nIt is not required to add it manually here."
)


class LoraList(QWidget):
    value_changed = pyqtSignal()

    open_folder_button: QToolButton | None = None
    last_filter = "All"

    def __init__(self, setting: Setting, parent=None):
        super().__init__(parent)
        self._items: list[LoraItem] = []
        self._style_arch = Arch.auto
        self._loras = FileFilter(root.files.loras)
        self._loras.available_only = True

        self._layout = QVBoxLayout()
        self._layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(self._layout)

        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_text_layout = QVBoxLayout()
        add_header(header_text_layout, setting)
        header_layout.addLayout(header_text_layout, 5)

        self._add_button = QPushButton(_("Add"), self)
        self._add_button.setMinimumWidth(100)
        self._add_button.clicked.connect(self._add_item)
        self._add_button.pressed.connect(self._start_add_hold_timer)
        self._add_button.released.connect(self._stop_add_hold_timer)
        header_layout.addWidget(self._add_button, 1)

        self._upload_button = QPushButton(icon("upload"), "  " + _("Upload"), self)
        self._upload_button.setToolTip(_("Import a LoRA file from your local system"))
        self._upload_button.clicked.connect(self._upload_lora)
        header_layout.addWidget(self._upload_button, 1)

        self._filter_combo = QComboBox(self)
        self._filter_combo.currentIndexChanged.connect(self._filter_changed)
        header_layout.addWidget(self._filter_combo, 2)

        self._refresh_button = QToolButton(self)
        self._refresh_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._refresh_button.setIcon(Krita.instance().icon("reload-preset"))
        self._refresh_button.setToolTip(_("Look for new LoRA files"))
        self._refresh_button.clicked.connect(root.connection.refresh)
        header_layout.addWidget(self._refresh_button, 0)

        if settings.server_mode is ServerMode.managed:
            open_folder = self.open_folder_button = QToolButton(self)
            open_folder.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            open_folder.setIcon(Krita.instance().icon("document-open"))
            open_folder.setToolTip(_("Open folder containing LoRA files"))
            header_layout.addWidget(open_folder, 0)

        self._layout.addLayout(header_layout)

        self._item_list = QVBoxLayout()
        self._item_list.setContentsMargins(0, 0, 0, 0)
        self._layout.addLayout(self._item_list)

        self._folders: list[str] | None = None
        self._filter_collect_timer = QTimer(self)
        self._filter_collect_timer.setSingleShot(True)
        self._filter_collect_timer.setInterval(0)
        self._filter_collect_timer.timeout.connect(self._collect_filters)

        root.files.loras.rowsInserted.connect(self._schedule_collect_filters)
        root.files.loras.rowsRemoved.connect(self._schedule_collect_filters)
        root.files.loras.dataChanged.connect(self._schedule_collect_filters)
        self._collect_filters()

    def _add_item(self, lora: dict | File | None = None):
        assert self._item_list is not None
        for i in self._items:
            if not i.is_active:
                item = i  # reuse existing item to avoid cost of creating new ones
                item.is_active = True
                break
        else:
            item = LoraItem(self._loras, parent=self)
            item.changed.connect(self._update_item)
            item.removed.connect(self._remove_item)
            self._items.append(item)

        item.set_style_arch(self._style_arch)
        if isinstance(lora, dict):
            item.value = lora
        elif isinstance(lora, File):
            item.value = {"name": lora.id, "strength": 1.0}
        else:
            item.reset()
        self._item_list.addWidget(item)
        self.value_changed.emit()

    def _start_add_hold_timer(self):
        if not hasattr(self, "_add_hold_timer"):
            self._add_hold_timer = QTimer(self)
            self._add_hold_timer.setSingleShot(True)
            self._add_hold_timer.setInterval(400)
            self._add_hold_timer.timeout.connect(self._show_lora_picker)
        self._add_hold_timer.start()

    def _stop_add_hold_timer(self):
        if hasattr(self, "_add_hold_timer"):
            self._add_hold_timer.stop()

    def _show_lora_picker(self):
        loras = [f for f in root.files.loras if f.source is not FileSource.unavailable]
        if self.filter_prefix:
            loras = [f for f in loras if f.id.startswith(self.filter_prefix)]
        if len(loras) < 2:
            return
        menu = QMenu(self)
        for lora in sorted(loras, key=lambda f: f.id.lower()):
            action = menu.addAction(lora.id)
            action.setToolTip(lora.id)
            action.triggered.connect(
                lambda _, file=lora: self._add_item(file)  # type: ignore[misc]
            )
        menu.exec(QCursor.pos())
        self._add_button.setDown(False)

    def set_style_arch(self, arch: Arch):
        self._style_arch = arch
        for item in self._items:
            item.set_style_arch(arch)

    def _remove_item(self, item: LoraItem):
        # removing and creating items is slow, hiding allows reuse
        item.is_active = False
        self._item_list.removeWidget(item)
        self.value_changed.emit()

    def begin_drag(self, item: LoraItem, pos: QPoint):
        self._drag_item = item
        self._drag_pos = pos
        self._drag_insert_at = -1
        item.setVisible(False)
        placeholder = QWidget(self)
        placeholder.setStyleSheet(
            f"background-color: transparent; border: 1px solid {theme.grey}; border-radius: 2px;"
        )
        placeholder.setFixedHeight(item.sizeHint().height())
        self._drag_placeholder = placeholder
        self._item_list.insertWidget(self._item_list.indexOf(item), placeholder)
        self._update_drag_indicator(pos)

    def update_drag(self, pos: QPoint):
        if getattr(self, "_drag_item", None) is None:
            return
        self._drag_pos = pos
        self._update_drag_indicator(pos)

    def end_drag(self, pos: QPoint):
        item = getattr(self, "_drag_item", None)
        if item is None:
            return
        index = self._update_drag_indicator(pos)
        if getattr(self, "_drop_line", None) is not None:
            self._drop_line.setVisible(False)
        self._item_list.removeWidget(self._drag_placeholder)
        self._drag_placeholder.deleteLater()
        self._drag_placeholder = None
        self._drag_item = None
        if index >= 0:
            self._items.remove(item)
            active = [i for i in self._items if i.is_active]
            inactive = [i for i in self._items if not i.is_active]
            active.insert(index, item)
            self._items[:] = active + inactive
            self._reorder_widgets()
            item.setVisible(True)
            self.value_changed.emit()
        else:
            item.setVisible(True)

    def _reorder_widgets(self):
        for item in self._items:
            if item.is_active:
                self._item_list.addWidget(item)

    def _update_drag_indicator(self, global_pos: QPoint) -> int:
        pos = self.mapFromGlobal(global_pos)
        active = [i for i in self._items if i.is_active and i is not self._drag_item]
        insert_at = len(active)
        y = pos.y()
        for n, item in enumerate(active):
            geo = item.geometry()
            if y < geo.center().y():
                insert_at = n
                break
        line = getattr(self, "_drop_line", None)
        if line is None:
            line = self._drop_line = QFrame(self)
            line.setFrameShape(QFrame.Shape.HLine)
            line.setStyleSheet(f"background-color: {theme.strong_highlight};")
            line.setFixedHeight(3)
            line.setVisible(False)
        width = max((i.width() for i in active), default=self.width())
        x = min((i.x() for i in active), default=0)
        if insert_at < len(active):
            geo = active[insert_at].geometry()
            line.setGeometry(x, geo.top() - 1, width, 3)
        elif active:
            geo = active[-1].geometry()
            line.setGeometry(x, geo.bottom() + 1, width, 3)
        line.raise_()
        line.setVisible(True)
        return insert_at


    def _update_item(self):
        self.value_changed.emit()

    def _schedule_collect_filters(self):
        if not self._filter_collect_timer.isActive():
            self._filter_collect_timer.start()

    def _collect_filters(self):
        folders: set[str] = set()
        for lora in root.files.loras:
            if lora.source is not FileSource.unavailable:
                norm = lora.id.replace("\\", "/")
                idx = norm.find("/")
                while idx != -1:
                    if idx > 0:
                        folders.add(norm[:idx])
                    idx = norm.find("/", idx + 1)
        sorted_folders = sorted(folders, key=str.lower)
        self._add_button.setEnabled(root.files.loras.rowCount() > 0)
        if sorted_folders == self._folders:
            return
        self._folders = sorted_folders
        prev_filter = self._filter_combo.currentText()
        with SignalBlocker(self._filter_combo):
            self._filter_combo.clear()
            self._filter_combo.addItem(icon("filter"), "All")
            folder_icon = Krita.instance().icon("document-open")
            for folder in sorted_folders:
                self._filter_combo.addItem(folder_icon, folder)
            if self._filter_combo.findText(LoraList.last_filter) >= 0:
                self._filter_combo.setCurrentText(LoraList.last_filter)
        if self._filter_combo.currentText() != prev_filter:
            self._filter_changed()

    def _set_filtered_names(self):
        LoraList.last_filter = self.filter
        for item in self._items:
            item.start_apply_filter()
        self._loras.name_prefix = self.filter_prefix
        for item in self._items:
            item.apply_filter()

    def _filter_changed(self):
        self._set_filtered_names()
        self.value_changed.emit()

    def _upload_lora(self):
        filepath = QFileDialog.getOpenFileName(
            self, _("Select LoRA file"), None, "LoRA files (*.safetensors)"
        )
        if filepath[0]:
            path = Path(filepath[0])
            if client := root.connection.client_if_connected:
                max_size = client.features.max_upload_size
                if max_size and path.stat().st_size > max_size:
                    _show_file_too_large_warning(max_size, self)
                    return
            file = File.local(path, FileFormat.lora)
            root.files.loras.add(file)
            self._add_item(file)

    @property
    def filter(self):
        return self._filter_combo.currentText()

    @property
    def filter_prefix(self):
        return self.filter if self.filter != "All" else ""

    def set_filter_from_style(self, folder: str):
        LoraList.last_filter = folder if folder else "All"
        self._filter_combo.setCurrentText(LoraList.last_filter)
        self._set_filtered_names()

    @property
    def value(self):
        return [item.value for item in self._items if item.is_active]

    @value.setter
    def value(self, v: list[dict | File]):
        for item in self._items:
            self._remove_item(item)
        for lora in v:
            self._add_item(lora)


def _show_file_too_large_warning(max_size: int, parent=None):
    msg = _("The file is too large to be uploaded. Files up to a size of {size} MB are supported.")
    QMessageBox.warning(parent, _("File too large"), msg.format(size=max_size / (1024**2)))


class SamplerWidget(QWidget):
    prefix: str

    value_changed = pyqtSignal()

    def __init__(self, prefix: str, title: str, parent):
        super().__init__(parent)
        self.prefix = prefix

        expander = ExpanderButton(title, self)

        self._preset = QComboBox(self)
        self._preset.setMinimumWidth(230)
        self._preset.currentIndexChanged.connect(self._select_preset)

        self._scheduler = QComboBox(self)
        self._scheduler.setMinimumWidth(140)
        self._scheduler.setToolTip(
            _("Override the noise schedule (scheduler) of the selected sampler preset")
        )
        self._scheduler.currentIndexChanged.connect(self.notify_changed)
        self._scheduler.currentIndexChanged.connect(self._update_info)
        cached_samplers, cached_schedulers = SamplerPresets.load_server_cache()
        self._server_samplers: list[str] = cached_samplers
        self._server_schedulers: list[str] = cached_schedulers
        self._combo_sampler_options: tuple[str, ...] = ()
        self._combo_scheduler_options: tuple[str, ...] = ()
        root.connection.models_changed.connect(self._server_options_changed)
        self._server_options_changed()
        settings.changed.connect(self._on_settings_changed)

        self._lock_params = SwitchWidget(self)
        self._lock_params.setToolTip(_("Keep current steps and CFG when switching the sampler"))
        self._lock_params.setChecked(getattr(settings, f"{prefix}lock_sampler_params", False))
        self._lock_params.toggled.connect(self._set_lock)

        header_layout = QHBoxLayout()
        header_layout.addWidget(self._lock_params)
        header_layout.addWidget(expander)
        header_layout.addStretch()
        header_layout.addWidget(self._scheduler)
        header_layout.addWidget(self._preset)

        anchor = _("Edit custom presets")
        self._user_presets_link = QLabel(f"<a href='samplers.json'>{anchor}</a>", self)
        self._user_presets_link.linkActivated.connect(self._open_user_presets)

        self._sampler_info = QLabel("", self)

        info_layout = QHBoxLayout()
        info_layout.addWidget(self._sampler_info)
        info_layout.addStretch()
        info_layout.addWidget(self._user_presets_link)

        self._steps = SliderSetting(StyleSettings.sampler_steps, self, 1, 100, suffix=" steps")
        self._steps.soft_max = 50
        self._steps.value_changed.connect(self.notify_changed)

        self._cfg = SliderSetting(StyleSettings.cfg_scale, self, 1.0, 24.0, decimals=1)
        self._cfg.soft_max = 12.0
        self._cfg.value_changed.connect(self.notify_changed)

        extended_layout = QVBoxLayout()
        extended_layout.setContentsMargins(16, 2, 0, 2)
        extended_layout.addLayout(info_layout)
        extended_layout.addWidget(self._steps)
        extended_layout.addWidget(self._cfg)

        self._extended = QWidget(self)
        self._extended.setLayout(extended_layout)
        self._extended.setVisible(False)
        expander.toggled.connect(self._extended.setVisible)

        layout = QVBoxLayout()
        layout.setContentsMargins(0, 4, 0, 0)
        layout.addLayout(header_layout)
        layout.addWidget(self._extended)
        self.setLayout(layout)

    @property
    def _preset_names(self) -> list[str]:
        return SamplerPresets.instance().names()

    @property
    def preset(self):
        name = self._preset.currentText()
        return SamplerPresets.instance()[name]

    def _select_preset(self, index: int):
        preset = self.preset
        if not self._lock_params.isChecked():
            self._steps.value = preset.steps
            self._cfg.value = preset.cfg
        self._update_info()
        self.notify_changed()

    def _update_options(self):
        samplers = self._server_samplers or _comfy_samplers
        schedulers = self._server_schedulers or scheduler_names()

        if settings.use_named_sampler_presets:
            presets = self._preset_names
            # Exclude raw ComfyUI sampler names already covered by a named preset to
            # avoid duplicates in the list (e.g. "euler" alongside "Euler Normal").
            covered = SamplerPresets.instance().covered_sampler_codes()
            sampler_options = presets + sorted(
                {name for name in samplers if name not in presets and name not in covered},
                key=str.casefold,
            )
        else:
            # Raw mode: show only ComfyUI sampler names, no custom preset names
            covered = SamplerPresets.instance().covered_sampler_codes()
            sampler_options = sorted(set(samplers) | covered, key=str.casefold)
        scheduler_options = sorted(set(schedulers), key=str.casefold)
        if (
            tuple(sampler_options) == self._combo_sampler_options
            and tuple(scheduler_options) == self._combo_scheduler_options
        ):
            return

        self._combo_sampler_options = tuple(sampler_options)
        self._combo_scheduler_options = tuple(scheduler_options)
        current_sampler = self._preset.currentText()
        current_scheduler = self._scheduler.currentData()
        with SignalBlocker(self._preset), SignalBlocker(self._scheduler):
            self._preset.clear()
            self._preset.addItems(sampler_options)
            resolved = self._find_equivalent_sampler(current_sampler)
            if resolved and self._preset.findText(resolved) >= 0:
                self._preset.setCurrentText(resolved)
            elif current_sampler:
                if self._preset.findText(current_sampler) < 0:
                    self._preset.addItem(current_sampler)
                self._preset.setCurrentText(current_sampler)

            self._scheduler.clear()
            self._scheduler.addItem(_("Preset Default"), "")
            for name in scheduler_options:
                self._scheduler.addItem(name, name)
            index = self._scheduler.findData(current_scheduler)
            if index >= 0:
                self._scheduler.setCurrentIndex(index)
            elif current_scheduler:
                self._scheduler.addItem(current_scheduler, current_scheduler)
                self._scheduler.setCurrentIndex(self._scheduler.count() - 1)
            else:
                self._scheduler.setCurrentIndex(0)

    def _server_options_changed(self):
        if client := root.connection.client_if_connected:
            nodes = client.models.node_inputs
            self._server_samplers = nodes.options("KSampler", "sampler_name")
            self._server_schedulers = nodes.options("KSampler", "scheduler")
            SamplerPresets.save_server_cache(self._server_samplers, self._server_schedulers)
        # When disconnected: keep existing values (from cache or last connection)
        if self.isVisible():
            self._update_options()

    def _on_settings_changed(self, name: str, value):
        if name == "use_named_sampler_presets" and self.isVisible():
            # Force combo rebuild when the display mode toggles
            self._combo_sampler_options = ()
            self._update_options()

    def _find_equivalent_sampler(self, name: str) -> str | None:
        """Return *name* if it exists in the current combo, otherwise find an
        equivalent entry by matching the underlying ComfyUI sampler code.
        Used to keep the selection intact when switching between named-preset
        and raw-name display modes."""
        options = self._combo_sampler_options
        if name in options:
            return name
        presets = SamplerPresets.instance()
        # Named preset → find its raw sampler code in the raw list
        try:
            raw_code = presets[name].sampler
            if raw_code in options:
                return raw_code
        except KeyError:
            pass
        # Raw sampler code → find a named preset that uses it
        for opt in options:
            try:
                if presets[opt].sampler == name:
                    return opt
            except KeyError:
                continue
        return None

    def _update_info(self, *args):
        preset = self.preset
        # Show the user-selected scheduler if overridden, otherwise the preset default
        scheduler = self._scheduler.currentData() or preset.scheduler
        text = "<b>" + _("Sampler") + f":</b> {preset.sampler} / {scheduler}"
        if preset.lora:
            text += f" +LoRA '{preset.lora}'"
        self._sampler_info.setText(text)

    def _open_user_presets(self):
        path = SamplerPresets.instance().write_stub()
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            # No associated application, open the folder instead
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))

    def notify_changed(self):
        self.value_changed.emit()

    def read(self, style: Style):
        self._update_options()
        sampler = getattr(style, f"{self.prefix}sampler")
        resolved = self._find_equivalent_sampler(sampler)
        with SignalBlocker(self._preset):
            if resolved and self._preset.findText(resolved) >= 0:
                self._preset.setCurrentText(resolved)
            elif sampler:
                if self._preset.findText(sampler) < 0:
                    self._preset.addItem(sampler)
                self._preset.setCurrentText(sampler)
        saved_scheduler = getattr(style, f"{self.prefix}scheduler", "")
        with SignalBlocker(self._scheduler):
            index = self._scheduler.findData(saved_scheduler)
            if index >= 0:
                self._scheduler.setCurrentIndex(index)
            elif saved_scheduler:
                self._scheduler.addItem(saved_scheduler, saved_scheduler)
                self._scheduler.setCurrentIndex(self._scheduler.count() - 1)
            else:
                self._scheduler.setCurrentIndex(0)
        self._steps.value = getattr(style, f"{self.prefix}sampler_steps")
        self._cfg.value = getattr(style, f"{self.prefix}cfg_scale")
        self._update_info()

    def _set_lock(self, checked: bool):
        setattr(settings, f"{self.prefix}lock_sampler_params", checked)
        settings.save()

    def write(self, style: Style):
        sampler = self._preset.currentText()
        if not sampler:
            return
        # Always persist using the named-preset name when one exists, so the
        # saved value survives a restart regardless of the display mode setting.
        if not settings.use_named_sampler_presets:
            for name in self._preset_names:
                try:
                    if SamplerPresets.instance()[name].sampler == sampler:
                        sampler = name
                        break
                except KeyError:
                    continue
        setattr(style, f"{self.prefix}sampler", sampler)
        setattr(style, f"{self.prefix}scheduler", self._scheduler.currentData())
        setattr(style, f"{self.prefix}sampler_steps", self._steps.value)
        setattr(style, f"{self.prefix}cfg_scale", self._cfg.value)
        SamplerPresets.instance().add_missing(sampler, self._steps.value, self._cfg.value)



class StylePresets(SettingsTab):
    def __init__(self, server: Server):
        super().__init__(_("Style Presets"))
        self.server = server

        self._style_list = QComboBox(self)
        self._style_list.currentIndexChanged.connect(self._change_style)

        self._create_style_button = QToolButton(self)
        self._create_style_button.setIcon(Krita.instance().icon("list-add"))
        self._create_style_button.setToolTip(_("Create a new style"))
        self._create_style_button.clicked.connect(self._create_style)

        self._duplicate_style_button = QToolButton(self)
        self._duplicate_style_button.setIcon(Krita.instance().icon("duplicate"))
        self._duplicate_style_button.setToolTip(_("Duplicate the current style"))
        self._duplicate_style_button.clicked.connect(self._duplicate_style)

        self._delete_style_button = QToolButton(self)
        self._delete_style_button.setIcon(Krita.instance().icon("deletelayer"))
        self._delete_style_button.setToolTip(_("Delete the current style"))
        self._delete_style_button.clicked.connect(self._delete_style)

        self._refresh_button = QToolButton(self)
        self._refresh_button.setIcon(Krita.instance().icon("reload-preset"))
        self._refresh_button.setToolTip(_("Look for new style files"))
        self._refresh_button.clicked.connect(Styles.list().reload)

        self._open_folder_button = QToolButton(self)
        self._open_folder_button.setIcon(Krita.instance().icon("document-open"))
        self._open_folder_button.setToolTip(_("Open folder containing style files"))
        self._open_folder_button.clicked.connect(self._open_style_folder)

        self._builtin_message = QLabel(_("Built-in styles cannot be modified."), self)
        self._builtin_message.setStyleSheet(f"font-style: italic; color: {theme.highlight};")
        self._builtin_message.setVisible(False)
        self._builtin_copy = QLabel("<a href='copy'>Click to edit a copy</a>", self)
        self._builtin_copy.linkActivated.connect(self._duplicate_style)
        self._builtin_copy.setVisible(False)

        self._show_builtin_checkbox = QCheckBox(_("Show pre-installed styles"), self)
        self._show_builtin_checkbox.setChecked(settings.show_builtin_styles)
        self._show_builtin_checkbox.toggled.connect(self.write)

        style_control_layout = QHBoxLayout()
        style_control_layout.setContentsMargins(0, 0, 0, 0)
        style_control_layout.addWidget(self._style_list)
        style_control_layout.addWidget(self._create_style_button)
        style_control_layout.addWidget(self._duplicate_style_button)
        style_control_layout.addWidget(self._delete_style_button)
        style_control_layout.addWidget(self._refresh_button)
        style_control_layout.addWidget(self._open_folder_button)
        builtin_layout = QHBoxLayout()
        builtin_layout.setContentsMargins(6, 1, 1, 1)
        builtin_layout.addWidget(self._builtin_message)
        builtin_layout.addWidget(self._builtin_copy)
        builtin_layout.addStretch()
        builtin_layout.addWidget(self._show_builtin_checkbox)
        frame_layout = QVBoxLayout()
        frame_layout.addLayout(style_control_layout)
        frame_layout.addLayout(builtin_layout)

        frame = QFrame(self)
        frame.setFrameStyle(QFrame.Shape.StyledPanel)
        frame.setLineWidth(1)
        frame.setLayout(frame_layout)
        self._layout.addWidget(frame)

        self._style_widgets: dict[str, SettingWidgetBase] = {}

        def add(name: str, widget: SettingWidgetBase | SettingWidget):
            self._style_widgets[name] = widget
            self._layout.addWidget(widget)
            widget.value_changed.connect(self.write)
            return widget

        add("name", TextSetting(StyleSettings.name, self))
        self._style_widgets["name"].value_changed.connect(self._update_name)

        checkpoints = FileFilter(root.files.checkpoints)
        checkpoints.available_only = True
        self._checkpoint_select = ComboBoxSetting(
            StyleSettings.checkpoints, model=checkpoints, parent=self
        )
        self._checkpoint_select.value_changed.connect(self.write)
        self._checkpoint_select.add_button(
            Krita.instance().icon("reload-preset"),
            _("Look for new checkpoint files"),
            root.connection.refresh,
        )
        self._layout.addWidget(self._checkpoint_select)

        self._checkpoint_warning = QLabel(self)
        self._checkpoint_warning.setStyleSheet(f"font-style: italic; color: {theme.yellow};")
        self._checkpoint_warning.setVisible(False)
        self._layout.addWidget(self._checkpoint_warning, alignment=Qt.AlignmentFlag.AlignRight)

        checkpoint_advanced = ExpanderButton(_("Checkpoint configuration (advanced)"), self)
        checkpoint_advanced.toggled.connect(self._toggle_checkpoint_advanced)
        self._layout.addWidget(checkpoint_advanced)

        self._arch_select = add(
            "architecture", ComboBoxSetting(StyleSettings.architecture, parent=self)
        )
        self._vae = add("vae", ComboBoxSetting(StyleSettings.vae, parent=self))
        self._text_encoder = add(
            "text_encoder", ComboBoxSetting(StyleSettings.text_encoder, parent=self)
        )
        self._clip_attention = [
            add("clip_attention_q", SliderSetting(StyleSettings.clip_attention_q, self, 0, 10, 2)),
            add("clip_attention_k", SliderSetting(StyleSettings.clip_attention_k, self, 0, 10, 2)),
            add("clip_attention_v", SliderSetting(StyleSettings.clip_attention_v, self, 0, 10, 2)),
            add(
                "clip_attention_out",
                SliderSetting(StyleSettings.clip_attention_out, self, 0, 10, 2),
            ),
        ]

        self._clip_skip = self._style_widgets["clip_skip"] = SpinBoxSetting(
            StyleSettings.clip_skip, self, 0, 12
        )
        self._clip_skip.value_changed.connect(self.write)
        self._layout.addWidget(self._clip_skip)
        self._clip_skip_check = self._clip_skip.add_checkbox(_("Override"))
        self._clip_skip_check.toggled.connect(self._toggle_clip_skip)

        self._resolution_spin = self._style_widgets["preferred_resolution"] = SpinBoxSetting(
            StyleSettings.preferred_resolution, self, 0, 8192, step=8
        )
        self._resolution_spin.value_changed.connect(self.write)
        self._layout.addWidget(self._resolution_spin)
        resolution_check = self._resolution_spin.add_checkbox(_("Override"))
        resolution_check.toggled.connect(self._toggle_preferred_resolution)

        self._zsnr = add(
            "v_prediction_zsnr", SwitchSetting(StyleSettings.v_prediction_zsnr, parent=self)
        )

        self._sag = add(
            "self_attention_guidance",
            SwitchSetting(StyleSettings.self_attention_guidance, parent=self),
        )

        self._attention_backend = add(
            "attention_backend",
            ComboBoxSetting(StyleSettings.attention_backend, parent=self),
        )

        self._prompt_enhance = add(
            "prompt_enhance",
            SwitchSetting(StyleSettings.prompt_enhance, parent=self),
        )

        self._checkpoint_advanced_widgets = [
            self._arch_select,
            self._vae,
            self._text_encoder,
            *self._clip_attention,
            self._clip_skip,
            self._resolution_spin,
            self._zsnr,
            self._sag,
            self._attention_backend,
            self._prompt_enhance,
        ]
        for widget in self._checkpoint_advanced_widgets:
            widget.indent = 1
        self._toggle_checkpoint_advanced(False)

        self._loras = LoraList(StyleSettings.loras, self)
        self._layout.addWidget(self._loras)
        self._loras.value_changed.connect(self.write)

        add("style_prompt", LineEditSetting(StyleSettings.style_prompt, self))
        add("negative_prompt", LineEditSetting(StyleSettings.negative_prompt, self))

        self._edit_style = add(
            "linked_edit_style", ComboBoxSetting(StyleSettings.linked_edit_style, parent=self)
        )

        self._refine_model = add(
            "linked_refine_model", ComboBoxSetting(StyleSettings.linked_refine_model, parent=self)
        )
        self._refine_model.value_changed.connect(self.write)

        sdesc = _("Configure sampler type, steps and CFG to tweak the quality of generated images.")
        add_header(self._layout, Setting(_("Sampler Settings"), "", sdesc))

        self._default_sampler = SamplerWidget("", _("Quality Preset (generate and upscale)"), self)
        self._default_sampler.value_changed.connect(self.write)
        self._layout.addWidget(self._default_sampler)

        self._live_sampler = SamplerWidget("live_", _("Performance Preset (live mode)"), self)
        self._live_sampler.value_changed.connect(self.write)
        self._layout.addWidget(self._live_sampler)

        self._layout.addStretch()

        if settings.server_mode is ServerMode.managed:
            self._checkpoint_select.add_button(
                Krita.instance().icon("document-open"),
                _("Open the folder where checkpoints are stored"),
                self._open_checkpoints_folder,
            )
        if self._loras.open_folder_button:
            self._loras.open_folder_button.clicked.connect(self._open_lora_folder)

        self._populate_style_list()
        Styles.list().changed.connect(self._update_style_list)

    @property
    def current_style(self) -> Style:
        styles = Styles.list()
        return styles.find(self._style_list.currentData()) or styles.default

    @current_style.setter
    def current_style(self, style: Style):
        index = self._style_list.findData(style.filename)
        if index >= 0:
            self._style_list.setCurrentIndex(index)
            self._read_style(style)

    def update_model_lists(self):
        with self._write_guard:
            self._read()

    def _create_style(self):
        cp = self._checkpoint_select.value
        new_style = Styles.list().create(checkpoint=str(cp))
        self.current_style = new_style

    def _duplicate_style(self):
        self.current_style = Styles.list().create(
            self.current_style.filename, copy_from=self.current_style
        )

    def _delete_style(self):
        Styles.list().delete(self.current_style)

    def _open_style_folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Styles.list().user_folder)))

    def _populate_style_list(self):
        for style in Styles.list().filtered():
            self._style_list.addItem(f"{style.name} ({style.filename})", style.filename)

    def _update_style_list(self):
        previous = None
        with SignalBlocker(self._style_list):
            if self._style_list.count() > 0:
                previous = self._style_list.currentData()
                self._style_list.clear()
            self._populate_style_list()
            if previous is not None:
                i = self._style_list.findData(previous)
                self._style_list.setCurrentIndex(max(0, i))
        self._change_style()

    def _update_name(self):
        index = self._style_list.currentIndex()
        style = self.current_style
        self._style_list.setItemText(index, f"{style.name} ({style.filename})")
        Styles.list().name_changed.emit()

    def _change_style(self):
        self._read_style(self.current_style)

    def _open_checkpoints_folder(self):
        arch = resolve_arch(self.current_style, root.connection.client_if_connected)
        if arch.is_sdxl_like or arch is Arch.sd15:
            self._open_folder(Path("models/checkpoints"))
        else:
            self._open_folder(Path("models/diffusion_models"))

    def _open_lora_folder(self):
        self._open_folder(Path("models/loras"))

    def _open_folder(self, subfolder: Path):
        if self.server.comfy_dir is not None:
            folder = self.server.path / subfolder
            folder.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _set_checkpoint_warning(self):
        self._checkpoint_warning.setVisible(False)
        if client := root.connection.client_if_connected:
            warn = []
            preferred_cp = self.current_style.preferred_checkpoint(client.models.checkpoints.keys())
            file = root.files.checkpoints.find(preferred_cp)
            if file is None:
                warn.append(_("The checkpoint used by this style is not installed."))

            arch = resolve_arch(self.current_style, client)
            if file and not client.supports_arch(arch):
                warn.append(
                    _(
                        "This is a {version} checkpoint, but the {version} workload has not been installed.",
                        version=arch.value,
                    )
                )

            if file and file.format is FileFormat.diffusion:
                vae_id = ResourceId(ResourceKind.vae, arch, "default")
                if client.models.resources.get(vae_id.string) is None:
                    paths = search_paths.get(vae_id.string, [])
                    text = _("The VAE for this diffusion model is not installed")
                    text += ": " + ", ".join(str(p) for p in paths)
                    warn.append(text)
                for te in arch.text_encoders:
                    te_id = ResourceId(ResourceKind.text_encoder, Arch.all, te)
                    if client.models.resources.get(te_id.string) is None:
                        paths = search_paths.get(te_id.string, [])
                        text = _("The text encoder for this diffusion model is not installed")
                        text += ": " + ", ".join(str(p) for p in paths)
                        warn.append(text)
            if warn:
                self._checkpoint_warning.setText("\n".join(warn))
                self._checkpoint_warning.setVisible(True)

    def _show_edit_style(self, style: Style):
        arch = resolve_arch(style, root.connection.client_if_connected)
        self._edit_style.visible = not arch.supports_edit

    def _setup_edit_style(self):
        client = root.connection.client_if_connected
        edit_styles = [(_("None"), "")]
        edit_styles.extend(
            (s.name, s.filename)
            for s in filter_supported_styles(Styles.list(), client)
            if s != self.current_style and resolve_arch(s, client).supports_edit
        )
        self._edit_style.set_items(edit_styles)
        refine_models = [(_("None"), "")]
        if client:
            default = client.models.default_upscaler
            for file in sorted(
                client.models.upscalers, key=lambda f: (f != default, _upscaler_order(f))
            ):
                if file == UpscalerName.fast_4x.value:
                    continue
                name = file.removesuffix(".safetensors").removesuffix(".pth")
                if file == default:
                    name = f"Default ({name})"
                elif file == UpscalerName.fast_2x.value:
                    name = f"Fast ({name})"
                elif file == UpscalerName.quality.value:
                    name = f"Quality ({name})"
                elif file == UpscalerName.sharp.value:
                    name = f"Sharp ({name})"
                elif file == UpscalerName.sharp_dejpeg.value:
                    name = f"Sharp/DeJPEG ({name})"
                elif file == UpscalerName.denoise_strong.value:
                    name = f"Denoise strong ({name})"
                elif file == UpscalerName.denoise_light.value:
                    name = f"Denoise light ({name})"
                refine_models.append((name, file))
        self._refine_model.set_items(refine_models)

    def _read_checkpoint(self, style: Style):
        if client := root.connection.client_if_connected:
            checkpoint = style.preferred_checkpoint(client.models.checkpoints.keys())
            self._checkpoint_select.value = checkpoint
        elif style.checkpoints:
            self._checkpoint_select.value = style.checkpoints[0]
        self._set_checkpoint_warning()
        self._show_edit_style(style)

    def _write_checkpoint(self, style: Style):
        value = self._checkpoint_select.value
        if isinstance(value, str) and value != "":
            style.checkpoints = [value]
        self._set_checkpoint_warning()
        self._show_edit_style(style)

    def _toggle_preferred_resolution(self, checked: bool):
        if checked and self._resolution_spin.value == 0:
            sd_ver = resolve_arch(self.current_style, root.connection.client_if_connected)
            self._resolution_spin.value = 640 if sd_ver is Arch.sd15 else 1024
        elif not checked and self._resolution_spin.value > 0:
            self._resolution_spin.value = 0

    def _toggle_clip_skip(self, checked: bool):
        if checked and self._clip_skip.value == 0:
            arch = resolve_arch(self.current_style, root.connection.client_if_connected)
            self._clip_skip.value = 1 if arch is Arch.sd15 else 2
        elif not checked and self._clip_skip.value > 0:
            self._clip_skip.value = 0

    def _toggle_checkpoint_advanced(self, checked: bool):
        for widget in self._checkpoint_advanced_widgets:
            widget.visible = checked

    def _show_builtin_info(self, style: Style):
        is_builtin = Styles.list().is_builtin(style)
        if self._builtin_message.isVisible() != is_builtin:
            self._builtin_message.setVisible(is_builtin)
            self._builtin_copy.setVisible(is_builtin)
            self._checkpoint_select.setEnabled(not is_builtin)
            self._loras.setEnabled(not is_builtin)
            for widget in self._style_widgets.values():
                widget.setEnabled(not is_builtin)
            for widget in self._checkpoint_advanced_widgets:
                widget.setEnabled(not is_builtin)
            self._default_sampler.setEnabled(not is_builtin)
            self._live_sampler.setEnabled(not is_builtin)

    def _enable_checkpoint_advanced(self):
        arch = resolve_arch(self.current_style, root.connection.client_if_connected)
        self._loras.set_style_arch(arch)
        if arch.is_sdxl_like:
            valid_archs = (Arch.auto, Arch.sdxl, Arch.illu, Arch.illu_v)
        elif arch.is_flux_like:
            valid_archs = (Arch.auto, Arch.flux, Arch.flux_k)
        elif arch.is_qwen_like:
            valid_archs = (Arch.auto, Arch.qwen, Arch.qwen_e, Arch.qwen_e_p)
        elif arch.is_flux2:
            valid_archs = (Arch.auto, Arch.flux2_4b, Arch.flux2_9b, Arch.flux3)
        else:
            valid_archs = (Arch.auto, arch)
        with SignalBlocker(self._arch_select):
            self._arch_select.set_items([(e.value, e.name) for e in valid_archs])
            if self.current_style.architecture in valid_archs:
                self._arch_select.value = self.current_style.architecture
        self._clip_skip_check.setEnabled(arch.supports_clip_skip)
        self._clip_skip.enabled = arch.supports_clip_skip and self.current_style.clip_skip > 0
        self._text_encoder.enabled = arch.has_llm_text_encoder
        self._zsnr.enabled = arch.supports_attention_guidance
        self._sag.enabled = arch.supports_attention_guidance
        self._prompt_enhance.enabled = arch.supports_prompt_enhance

    def _read_style(self, style: Style):
        with self._write_guard:
            for name, widget in self._style_widgets.items():
                widget.value = getattr(style, name)
            self._loras.value = style.loras  # type: ignore
            self._loras.set_filter_from_style(style.lora_folder)
            self._refine_model.value = style.linked_refine_model
            self._default_sampler.read(style)
            self._live_sampler.read(style)
        self._show_builtin_info(style)
        self._read_checkpoint(style)
        self._enable_checkpoint_advanced()
        self._resolution_spin.enabled = style.preferred_resolution > 0

    def _read(self):
        self._show_builtin_checkbox.setChecked(settings.show_builtin_styles)
        if client := root.connection.client_if_connected:
            default_vae = cast(str, StyleSettings.vae.default)
            self._style_widgets["vae"].set_items([default_vae] + client.models.vae)
            default_te = cast(str, StyleSettings.text_encoder.default)
            self._style_widgets["text_encoder"].set_items(
                [default_te] + client.models.text_encoders
            )
        self._setup_edit_style()
        self._read_style(self.current_style)

    def _write(self):
        if settings.show_builtin_styles != self._show_builtin_checkbox.isChecked():
            settings.show_builtin_styles = self._show_builtin_checkbox.isChecked()
        style = self.current_style
        for name, widget in self._style_widgets.items():
            if widget.value is not None:
                setattr(style, name, widget.value)
        style.loras = self._loras.value
        style.lora_folder = "" if self._loras.filter == "All" else self._loras.filter
        style.linked_refine_model = self._refine_model.value
        self._write_checkpoint(style)
        self._default_sampler.write(style)
        self._live_sampler.write(style)
        self._enable_checkpoint_advanced()
        style.save()
