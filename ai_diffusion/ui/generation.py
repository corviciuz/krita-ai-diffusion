from __future__ import annotations

import json
from textwrap import wrap as wrap_text
from typing import ClassVar, cast
from weakref import WeakKeyDictionary

from PyQt6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QMetaObject,
    QPoint,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUuid,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QColor,
    QGuiApplication,
    QIcon,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..backend.api import InpaintContext
from ..backend.resources import Arch
from ..backend.workflow import FillMode, InpaintMode
from ..image import Bounds, Extent, Image
from ..localization import translate as _
from ..model.jobs import Job, JobKind, JobParams, JobQueue, JobState
from ..model.model import DocumentModel, ProgressKind, Workspace
from ..model.properties import Bind, Binding, bind, bind_combo, bind_toggle
from ..model.region import RootRegion
from ..model.root import root
from ..settings import settings
from ..style import Styles
from ..util import ensure, flatten, is_one, sequence_equal
from . import theme
from .region import RegionPromptWidget
from .widget import (
    ErrorBox,
    GenerateButton,
    QueueButton,
    StrengthWidget,
    StyleSelectWidget,
    WorkspaceSelectWidget,
    create_wide_tool_button,
)

_thumbnail_cache: WeakKeyDictionary[Job, dict[int, tuple[bool, QIcon]]] = WeakKeyDictionary()


class HistoryWidget(QListWidget):
    _model: DocumentModel
    _connections: list[QMetaObject.Connection]
    _last_job_params: JobParams | None = None

    item_activated = pyqtSignal(QListWidgetItem)

    _thumb_size = 96
    _applied_icon = Image.load(theme.icon_path / "star.png")
    _placeholder_icon: ClassVar[QIcon | None] = None
    _list_css = f"""
        QListWidget {{ background-color: transparent; }}
        QListWidget::item:selected {{ border: 1px solid {theme.grey}; }}
    """
    _button_css = f"""
        QPushButton {{
            border: 1px solid {theme.grey};
            background: {"rgba(64, 64, 64, 170)" if theme.is_dark else "rgba(240, 240, 240, 160)"};
            padding: 2px;
        }}
        QPushButton:hover {{
            background: {"rgba(72, 72, 72, 210)" if theme.is_dark else "rgba(240, 240, 240, 200)"};
        }}
    """

    def __init__(self, parent: QWidget | None):
        super().__init__(parent)
        self._model = root.active_model
        self._connections = []
        self._auto_scroll = True

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setIconSize(theme.screen_scale(self, QSize(self._thumb_size, self._thumb_size)))
        self.setFrameStyle(QFrame.Shape.NoFrame)
        self.setStyleSheet(self._list_css)
        self.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.setDragEnabled(False)
        self.itemClicked.connect(self.handle_preview_click)
        self.itemDoubleClicked.connect(self.item_activated)
        self.itemSelectionChanged.connect(self.select_item)

        self._apply_button = QPushButton(theme.icon("apply"), _("Apply"), self)
        self._apply_button.setStyleSheet(self._button_css)
        self._apply_button.setVisible(False)
        self._apply_button.clicked.connect(self._activate_selection)

        self._context_button = QPushButton(theme.icon("context"), "", self)
        self._context_button.setStyleSheet(self._button_css)
        self._context_button.setVisible(False)
        self._context_button.clicked.connect(self._show_context_menu_dropdown)

        f = self.fontMetrics()
        self._apply_button.setFixedHeight(f.height() + 8)
        self._context_button.setFixedWidth(f.height() + 8)
        if scrollbar := self.verticalScrollBar():
            scrollbar.valueChanged.connect(self._on_scroll_changed)
            scrollbar.rangeChanged.connect(self._on_scroll_range_changed)

        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)

        settings.changed.connect(self._refresh_tooltips)

    @property
    def model_(self):
        return self._model

    @model_.setter
    def model_(self, model: DocumentModel):
        Binding.disconnect_all(self._connections)
        self._model = model
        jobs = model.jobs
        self._connections = [
            jobs.selection_changed.connect(self.update_selection),
            jobs.job_finished.connect(self.add),
            jobs.job_cancelled.connect(self.on_job_cancelled),
            jobs.job_discarded.connect(self.remove),
            jobs.result_used.connect(self.update_image_thumbnail),
            jobs.result_discarded.connect(self.remove_image),
            jobs.results_loaded.connect(self._on_results_loaded),
            jobs.step_preview_updated.connect(self.update_step_preview),
        ]
        self.rebuild()
        self.update_selection()

    def cleanup(self):
        Binding.disconnect_all(self._connections)
        try:
            settings.changed.disconnect(self._refresh_tooltips)
        except TypeError:
            pass

    @classmethod
    def _get_placeholder_icon(cls) -> QIcon:
        if cls._placeholder_icon is None:
            size = cls._thumb_size * 2
            pixmap = QPixmap(size, size)
            pixmap.fill(QColor(128, 128, 128, 32))
            cls._placeholder_icon = QIcon(pixmap)
        return cls._placeholder_icon

    def add(self, job: Job):
        if not self.is_finished(job):
            return  # Only finished diffusion/animation jobs have images to show

        existing_item = self._find(JobQueue.Item(ensure(job.id), 0))
        if existing_item is not None:
            if isinstance(existing_item, ProgressListItem):
                existing_item.stop_progress()
            existing_item.setIcon(self._image_thumbnail(job, 0))
            existing_item.setText(self._generation_time_text(job))
            if job.kind is JobKind.diffusion and not job.params.is_layered:
                for i in range(1, len(job.results)):
                    self._add_item(job, QListWidgetItem(self._image_thumbnail(job, i), None), i)
            return

        if not JobParams.equal_ignore_seed(self._last_job_params, job.params):
            self._last_job_params = job.params
            prompt = job.params.name if job.params.name != "" else "<no prompt>"
            strength = job.params.metadata.get("strength", 1.0)
            strength = f"{strength * 100:.0f}% - " if not is_one(strength) else ""

            header = QListWidgetItem(f"{job.timestamp.astimezone():%H:%M} - {strength}{prompt}")
            header.setFlags(Qt.ItemFlag.NoItemFlags)
            header.setData(Qt.ItemDataRole.UserRole, job.id)
            header.setData(Qt.ItemDataRole.ToolTipRole, job.params.prompt)
            header.setSizeHint(QSize(9999, self.fontMetrics().lineSpacing() + 4))
            header.setTextAlignment(Qt.AlignmentFlag.AlignLeft)
            self.addItem(header)

        is_loaded = job.results.is_loaded
        count = len(job.results)
        if job.kind is JobKind.diffusion:
            item_count = 1 if job.params.is_layered else count
            for i in range(item_count):
                icon = self._image_thumbnail(job, i) if is_loaded else self._get_placeholder_icon()
                self._add_item(job, QListWidgetItem(icon, None), i)

        if job.kind is JobKind.animation:
            if is_loaded:
                icons = [self._image_thumbnail(job, i) for i in range(count)]
            else:
                icons = [self._get_placeholder_icon()]
            self._add_item(job, AnimatedListItem(icons))

    def _on_results_loaded(self, job: Job):
        if job.id is None:
            return
        found = False
        for row in range(self.count() - 1, -1, -1):
            item = self.item(row)
            if item is None:
                continue
            item_job_id, index = self.item_info(item)
            if item_job_id != job.id:
                if found:
                    break
                continue
            found = True
            if index is None:
                continue
            if isinstance(item, AnimatedListItem):
                item.set_images([self._image_thumbnail(job, i) for i in range(len(job.results))])
            elif index < len(job.results):
                item.setIcon(self._image_thumbnail(job, index))

    def update_step_preview(self, job: Job, image: Image):
        if job.id is None:
            return
        item = self._find(JobQueue.Item(job.id, 0))
        if item is None:
            if not JobParams.equal_ignore_seed(self._last_job_params, job.params):
                self._last_job_params = job.params
                prompt = job.params.name if job.params.name != "" else "<no prompt>"
                strength = job.params.metadata.get("strength", 1.0)
                strength = f"{strength * 100:.0f}% - " if not is_one(strength) else ""

                header = QListWidgetItem(f"{job.timestamp.astimezone():%H:%M} - {strength}{prompt}")
                header.setFlags(Qt.ItemFlag.NoItemFlags)
                header.setData(Qt.ItemDataRole.UserRole, job.id)
                header.setData(Qt.ItemDataRole.ToolTipRole, job.params.prompt)
                header.setSizeHint(QSize(9999, self.fontMetrics().lineSpacing() + 4))
                header.setTextAlignment(Qt.AlignmentFlag.AlignLeft)
                self.addItem(header)

            progress_item = ProgressListItem(image, self._thumb_size)
            self._add_item(job, progress_item, 0)
            if self._model.jobs.selection and self._model.jobs.selection[0].job == job.id:
                progress_item.setSelected(True)
        elif isinstance(item, ProgressListItem):
            item.update_image(image)

    def on_job_cancelled(self, job: Job):
        if job.id is None:
            return
        if item := self._find(JobQueue.Item(job.id, 0)):
            if isinstance(item, ProgressListItem):
                item.stop_progress()

    def _add_item(self, job: Job, item: QListWidgetItem, index=0):
        item.setData(Qt.ItemDataRole.UserRole, job.id)
        item.setData(Qt.ItemDataRole.UserRole + 1, index)
        item.setData(Qt.ItemDataRole.ToolTipRole, self._job_info(job.params))
        item.setText(self._generation_time_text(job))
        item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.addItem(item)

    def _generation_time_text(self, job: Job):
        if settings.show_generation_time and job.generation_time is not None:
            return _("{time}", time=f"{job.generation_time:.2f} s")
        return ""

    _job_info_translations: ClassVar[dict[str, str]] = {
        "prompt": _("Prompt"),
        "prompt_eval": _("Prompt (Evaluated)"),
        "prompt_final": _("Prompt (Final)"),
        "negative_prompt": _("Negative Prompt"),
        "negative_prompt_eval": _("Negative Prompt (Evaluated)"),
        "negative_prompt_final": _("Negative Prompt (Final)"),
        "style": _("Style"),
        "strength": _("Strength"),
        "checkpoint": _("Model"),
        "loras": _("LoRA"),
        "sampler": _("Sampler"),
        "scheduler": _("Scheduler"),
        "refine": _("Refine"),
        "seed": _("Seed"),
        "steps": _("Sampler Steps"),
        "guidance": _("Guidance Strength (CFG Scale)"),
        "control": _("Control Layers"),
    }

    def _job_info(self, params: JobParams):
        title = params.name if params.name != "" else "<no prompt>"
        if len(title) > 70:
            title = title[:66] + "..."
        if not is_one(params.strength):
            title = f"{title} @ {params.strength * 100:.0f}%"
        style = Styles.list().find(params.style)
        strings: list[str | list[str]] = [
            title + "\n",
            _("Click to toggle preview, double-click to apply."),
            "",
        ]
        for key, value in params.metadata.items():
            if key not in self._job_info_translations:
                continue
            if not settings.show_full_prompt_tooltip and (
                key.endswith("_eval") or key.endswith("_final")
            ):
                continue
            if key == "style" and style:
                value = style.name
            if isinstance(value, list) and len(value) == 0:
                continue
            if key == "loras" and isinstance(value, list) and isinstance(value[0], dict):
                value = " | ".join(
                    f"{v.get('name')} ({v.get('weight', v.get('strength', '?'))})"
                    for v in value
                    if v.get("enabled", True)
                )
            if key == "control" and isinstance(value, list) and isinstance(value[0], dict):
                control_text = []
                for v in value:
                    t = f"{v.get('mode')}: {v.get('image', '')[:30]} @{v.get('strength', '?')}"
                    control_text.append(t)
                value = " | ".join(control_text)
            s = f"{self._job_info_translations.get(key, key)}: {value}"
            s = wrap_text(s, 80, subsequent_indent=" ")
            strings.append(s)
        strings.append(_("Seed") + f": {params.seed}")
        return "\n".join(flatten(strings))

    def _refresh_tooltips(self, name: str, _value: object):
        if name == "show_generation_time":
            for i in range(self.count()):
                item = self.item(i)
                if item is None or self._is_header(item):
                    continue
                job_id, _ = self.item_info(item)
                if job := self._model.jobs.find(job_id):
                    item.setText(self._generation_time_text(job))
            return
        if name != "show_full_prompt_tooltip":
            return
        for i in range(self.count()):
            item = self.item(i)
            if item is None or self._is_header(item):
                continue
            job_id = item.data(Qt.ItemDataRole.UserRole)
            if not isinstance(job_id, str):
                continue
            if job := self._model.jobs.find(job_id):
                item.setData(Qt.ItemDataRole.ToolTipRole, self._job_info(job.params))

    def remove(self, job: Job):
        self._remove_items(ensure(job.id))

    def remove_image(self, id: JobQueue.Item):
        if job := self._model.jobs.find(id.job):
            _thumbnail_cache.pop(job, None)
        self._remove_items(id.job, id.image)

    def _remove_items(self, job_id: str, image_index: int = -1):
        def _job_id(item: QListWidgetItem | None):
            return item.data(Qt.ItemDataRole.UserRole) if item else None

        item_was_selected = False
        with theme.SignalBlocker(self):
            # Remove all the job's items before triggering potential selection changes
            current = next((i for i in range(self.count()) if _job_id(self.item(i)) == job_id), -1)
            if current >= 0:
                item = self.item(current)
                while item and _job_id(item) == job_id:
                    _, index = self.item_info(item)
                    if image_index == index or (index is not None and image_index == -1):
                        item_was_selected = item_was_selected or item.isSelected()
                        self.takeItem(current)
                    else:
                        if index and index > image_index:
                            item.setData(Qt.ItemDataRole.UserRole + 1, index - 1)
                        current += 1
                    item = self.item(current)

        if item_was_selected:
            self._model.jobs.selection = []
        else:
            self.update_apply_button()  # selection may have moved

        for i in range(self.count()):
            item = self.item(i)
            next_item = self.item(i + 1)
            if item and self._is_header(item) and next_item and self._is_header(next_item):
                self.takeItem(i)

    def update_selection(self):
        current = [self._item_data(i) for i in self.selectedItems()]
        changed = not sequence_equal(self._model.jobs.selection, current)

        with theme.SignalBlocker(self):
            for i in range(self.count()):
                item = self.item(i)
                if item and item.type() == QListWidgetItem.ItemType.UserType:
                    cast(AnimatedListItem, item).stop_animation()

            if changed:  # don't mess with widget's state if it already matches
                self.clearSelection()

            for selection in self._model.jobs.selection:
                if item := self._find(selection):
                    if changed:
                        item.setSelected(True)
                    if item.type() == QListWidgetItem.ItemType.UserType:
                        cast(AnimatedListItem, item).start_animation()

        self.update_apply_button()

    def update_apply_button(self):
        selected = self.selectedItems()
        if len(selected) > 0:
            rect = self.visualItemRect(selected[0])
            font = self._apply_button.fontMetrics()
            context_visible = rect.width() >= 0.6 * self.iconSize().width()
            apply_text_visible = font.horizontalAdvance(_("Apply")) < 0.35 * rect.width()
            apply_pos = QPoint(rect.left() + 3, rect.bottom() - self._apply_button.height() - 2)
            if context_visible:
                cw = self._context_button.width()
                context_pos = QPoint(rect.right() - cw - 2, apply_pos.y())
                context_size = QSize(cw, self._apply_button.height())
            else:
                context_pos = QPoint(rect.right(), apply_pos.y())
                context_size = QSize(0, 0)
            apply_size = QSize(context_pos.x() - rect.left() - 5, self._apply_button.height())
            self._apply_button.setVisible(True)
            self._apply_button.move(apply_pos)
            self._apply_button.resize(apply_size)
            self._apply_button.setText(_("Apply") if apply_text_visible else "")
            self._context_button.setVisible(context_visible)
            if context_visible:
                self._context_button.move(context_pos)
                self._context_button.resize(context_size)
        else:
            self._apply_button.setVisible(False)
            self._context_button.setVisible(False)

    def update_image_thumbnail(self, id: JobQueue.Item):
        if item := self._find(id):
            job = ensure(self._model.jobs.find(id.job))
            item.setIcon(self._image_thumbnail(job, id.image))

    def select_item(self):
        self._model.jobs.selection = [self._item_data(i) for i in self.selectedItems()]

    def _toggle_selection(self):
        self._model.jobs.toggle_selection()

    def _activate_selection(self):
        items = self.selectedItems()
        if len(items) > 0:
            self.item_activated.emit(items[0])

    def is_finished(self, job: Job):
        return job.kind in [JobKind.diffusion, JobKind.animation] and job.state is JobState.finished

    def _on_scroll_changed(self, value: int):
        if scrollbar := self.verticalScrollBar():
            tolerance = min(4, max(0, scrollbar.singleStep() - 1))
            self._auto_scroll = value >= scrollbar.maximum() - tolerance
        self.update_apply_button()

    def _on_scroll_range_changed(self, _min: int, max_val: int):
        if self._auto_scroll and (scrollbar := self.verticalScrollBar()):
            if not scrollbar.isSliderDown():
                scrollbar.setValue(max_val)

    def rebuild(self):
        self._auto_scroll = True
        self._last_job_params = None
        with theme.SignalBlocker(self):
            self.setUpdatesEnabled(False)
            try:
                self.clear()
                for job in filter(self.is_finished, self._model.jobs):
                    self.add(job)
            finally:
                self.setUpdatesEnabled(True)
        self.scrollToBottom()

    def item_info(self, item: QListWidgetItem) -> tuple[str, int]:  # job id, image index
        return item.data(Qt.ItemDataRole.UserRole), item.data(Qt.ItemDataRole.UserRole + 1)

    @property
    def selected_job(self) -> Job | None:
        items = self.selectedItems()
        if len(items) > 0:
            job_id, _ = self.item_info(items[0])
            return self._model.jobs.find(job_id)
        return None

    def handle_preview_click(self, item: QListWidgetItem):
        if self._is_header(item) and item.text() != "" and item.text() != "<no prompt>":
            if clipboard := QGuiApplication.clipboard():
                prompt = item.data(Qt.ItemDataRole.ToolTipRole)
                clipboard.setText(prompt)

    def mousePressEvent(self, e: QMouseEvent | None):
        if (  # make single click deselect current item (usually requires Ctrl+click)
            e is not None
            and e.button() == Qt.MouseButton.LeftButton
            and e.modifiers() == Qt.KeyboardModifier.NoModifier
        ):
            item = self.itemAt(e.pos())
            if item is not None and item.isSelected():
                self.clearSelection()
                e.accept()
                return
        super().mousePressEvent(e)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.update_apply_button()

    def event(self, e: QEvent | None):
        assert e is not None
        # Disambiguate shortcut events which Krita overrides
        if e.type() == QEvent.Type.ShortcutOverride:
            assert isinstance(e, QKeyEvent)
            if e.matches(QKeySequence.StandardKey.Delete):
                self._discard_image(confirm=False)
                e.accept()
            elif e.key() == Qt.Key.Key_Space:
                self._toggle_selection()
                e.accept()
        return super().event(e)

    def _find(self, id: JobQueue.Item):
        items = (ensure(self.item(i)) for i in range(self.count()))
        return next((item for item in items if self._item_data(item) == id), None)

    @staticmethod
    def _is_header(item: QListWidgetItem):
        return item.data(Qt.ItemDataRole.UserRole + 1) is None

    def _item_data(self, item: QListWidgetItem):
        return JobQueue.Item(
            item.data(Qt.ItemDataRole.UserRole), item.data(Qt.ItemDataRole.UserRole + 1)
        )

    def _image_thumbnail(self, job: Job, index: int):
        used = job.result_was_used(index)
        job_cache = _thumbnail_cache.setdefault(job, {})
        cached = job_cache.get(index)
        if cached is not None and cached[0] == used:
            return cached[1]
        if job.thumbnails is not None and index < len(job.thumbnails):
            thumb = Image.copy(job.thumbnails[index]) if used else job.thumbnails[index]
        else:
            image = job.results[index]
            # Use 2x thumb size for good quality on high-DPI screens
            thumb = Image.scale_to_fit(image, Extent(self._thumb_size * 2, self._thumb_size * 2))
        min_height = min(4 * self._apply_button.height(), 2 * self._thumb_size)
        if thumb.extent.height < min_height:
            thumb = Image.crop(thumb, Bounds(0, 0, thumb.extent.width, min_height))
        if used:  # add tiny star icon to mark used results
            thumb.draw_image(self._applied_icon, offset=(thumb.extent.width - 28, 4))
        icon = thumb.to_icon()
        job_cache[index] = (used, icon)
        return icon

    def _show_context_menu(self, pos: QPoint):
        item = self.itemAt(pos)
        if item is not None:
            job = self._model.jobs.find(self._item_data(item).job)
            menu = QMenu(self)
            menu.addAction(_("Copy Prompt"), self._copy_prompt)
            menu.addAction(_("Copy Prompt (Evaluated)"), self._copy_prompt_evaluated)
            menu.addAction(_("Copy Strength"), self._copy_strength)
            style_action = ensure(menu.addAction(_("Copy Style"), self._copy_style))
            if job is None or Styles.list().find(job.params.style) is None:
                style_action.setEnabled(False)
            menu.addAction(_("Copy Seed"), self._copy_seed)
            menu.addAction(_("Info to Clipboard"), self._info_to_clipboard)
            menu.addSeparator()
            save_action = ensure(menu.addAction(_("Save Image"), self._save_image))
            if self._model.document.filename == "":
                tt = _(
                    "Save as separate image to the same folder as the document.\nMust save the document first!"
                )
                save_action.setEnabled(False)
                save_action.setToolTip(tt)
                menu.setToolTipsVisible(True)
            menu.addAction(_("Discard Image"), self._discard_image)
            menu.addSeparator()
            menu.addAction(_("Clear History"), self._clear_all)
            menu.exec(self.mapToGlobal(pos))

    def _show_context_menu_dropdown(self):
        pos = self._context_button.pos()
        pos.setY(pos.y() + self._context_button.height())
        self._show_context_menu(pos)

    def _copy_prompt(self, evaluated=False):
        if job := self.selected_job:
            positive = "prompt_eval" if evaluated else "prompt"
            prompt = job.params.metadata.get(positive, job.params.prompt)
            active = self._model.active_regions.active_or_root
            active.positive = prompt
            if isinstance(active, RootRegion):
                negative = "negative_prompt_eval" if evaluated else "negative_prompt"
                active.negative = job.params.metadata.get(
                    negative, job.params.metadata.get("negative_prompt", "")
                )

            if clipboard := QGuiApplication.clipboard():
                clipboard.setText(prompt)

            if self._model.workspace is Workspace.custom and self._model.document.is_active:
                self._model.custom.try_set_params(job.params.metadata)

    def _copy_prompt_evaluated(self):
        self._copy_prompt(evaluated=True)

    def _copy_strength(self):
        if job := self.selected_job:
            self._model.strength = job.params.strength

    def _copy_style(self):
        if (job := self.selected_job) and (style := Styles.list().find(job.params.style)):
            self._model.style = style

    def _copy_seed(self):
        if job := self.selected_job:
            self._model.fixed_seed = True
            self._model.seed = job.params.seed

    def _info_to_clipboard(self):
        if (job := self.selected_job) and (clipboard := QGuiApplication.clipboard()):
            style = Styles.list().find(job.params.style)
            data = job.params.metadata.copy()
            if style:
                data["style"] = f"{style.name} ({style.filename})"
            data["seed"] = job.params.seed
            text = json.dumps(data, indent=2)
            clipboard.setText(text)

    def _save_image(self):
        items = self.selectedItems()
        for item in items:
            job_id, image_index = self.item_info(item)
            self._model.save_result(job_id, image_index)

    def _discard_image(self, confirm=True):
        confirm = confirm and settings.confirm_discard_image
        reply = QMessageBox.StandardButton.Yes
        if confirm:
            reply = QMessageBox.warning(
                self,
                _("Discard Image"),
                _("Are you sure you want to discard the selected images?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
        if reply == QMessageBox.StandardButton.Yes:
            items = self.selectedItems()
            next_item = self.row(items[0]) if len(items) > 0 else -1
            for item in items:
                job_id, image_index = self.item_info(item)
                self._model.jobs.discard(job_id, image_index)
            if next_item >= 0:
                self.setCurrentRow(next_item, QItemSelectionModel.SelectionFlag.Current)

    def _clear_all(self):
        reply = QMessageBox.warning(
            self,
            _("Clear History"),
            _("Are you sure you want to discard all generated images?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._model.jobs.clear()
            with theme.SignalBlocker(self):
                self.clear()
            self._last_job_params = None
            self._model.hide_preview(delete_layer=True)


class HistoryStack(QStackedWidget):
    item_activated = pyqtSignal(QListWidgetItem)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._widgets: dict[DocumentModel, HistoryWidget] = {}
        self._current = self._create_widget(root.active_model)
        self.setCurrentWidget(self._current)
        root.model_removed.connect(self._remove_model)

    def _create_widget(self, model: DocumentModel) -> HistoryWidget:
        w = HistoryWidget(self)
        w.item_activated.connect(self.item_activated)
        w.model_ = model
        self._widgets[model] = w
        self.addWidget(w)
        return w

    @property
    def current(self) -> HistoryWidget:
        return self._current

    @property
    def model(self) -> DocumentModel:
        return self._current.model_

    @model.setter
    def model(self, model: DocumentModel):
        w = self._widgets.get(model)
        if w is None:
            w = self._create_widget(model)
        self._current = w
        self.setCurrentWidget(w)
        w.update_apply_button()

    def _remove_model(self, model: DocumentModel):
        if w := self._widgets.pop(model, None):
            w.cleanup()
            self.removeWidget(w)
            w.deleteLater()


class AnimatedListItem(QListWidgetItem):
    def __init__(self, images: list[QIcon]):
        super().__init__(images[0], None, type=QListWidgetItem.ItemType.UserType)
        self._images = images
        self._current = 0
        self._is_running = False
        self._timer = QTimer()
        self._timer.setSingleShot(False)
        self._timer.timeout.connect(self._next_frame)

    def set_images(self, images: list[QIcon]):
        self._images = images
        self._current = 0
        self.setIcon(images[0])

    def start_animation(self):
        if not self._is_running:
            self._is_running = True
            self._timer.start(40)

    def stop_animation(self):
        if self._is_running:
            self._timer.stop()
            self._is_running = False
            self._current = 0
            self.setIcon(self._images[self._current])

    def _next_frame(self):
        self._current = (self._current + 1) % len(self._images)
        self.setIcon(self._images[self._current])


class ProgressListItem(QListWidgetItem):
    _thumb_size: int
    _base_image: Image
    _spinner_angle: int = 0
    _timer: QTimer
    _is_running: bool = False

    def __init__(self, image: Image, thumb_size: int):
        super().__init__()
        self._thumb_size = thumb_size
        self._base_image = image
        self._timer = QTimer()
        self._timer.setSingleShot(False)
        self._timer.timeout.connect(self._tick)
        self._render()
        self.start_progress()

    def start_progress(self):
        if not self._is_running:
            self._is_running = True
            self._timer.start(50)

    def stop_progress(self):
        if self._is_running:
            self._timer.stop()
            self._is_running = False
            self.setIcon(self._create_thumb(self._base_image, draw_spinner=False).to_icon())

    def update_image(self, image: Image):
        self._base_image = image
        self._render()

    def _tick(self):
        self._spinner_angle = (self._spinner_angle + 30) % 360
        self._render()

    def _create_thumb(self, image: Image, draw_spinner: bool) -> Image:
        thumb = Image.scale_to_fit(image, Extent(self._thumb_size * 2, self._thumb_size * 2))
        min_height = 2 * self._thumb_size
        if thumb.extent.height < min_height:
            thumb = Image.crop(thumb, Bounds(0, 0, thumb.extent.width, min_height))
        if draw_spinner:
            self._draw_spinner(thumb)
        return thumb

    def _draw_spinner(self, thumb: Image):
        painter = QPainter(thumb._qimage)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        size = 28
        padding = 8
        x = thumb.extent.width - size - padding
        y = padding

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 160))
        painter.drawEllipse(QRectF(float(x), float(y), float(size), float(size)))

        pen = QPen(QColor(255, 255, 255, 240), 2.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        rect = QRectF(float(x + 4), float(y + 4), float(size - 8), float(size - 8))
        start_angle = int(self._spinner_angle * 16)
        span_angle = 270 * 16
        painter.drawArc(rect, start_angle, span_angle)

        painter.end()

    def _render(self):
        thumb = self._create_thumb(self._base_image, draw_spinner=self._is_running)
        self.setIcon(thumb.to_icon())


class CustomInpaintWidget(QWidget):
    _model: DocumentModel
    _model_bindings: list[QMetaObject.Connection | Binding]

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._model = root.active_model
        self._model_bindings = []

        self.use_inpaint_button = QCheckBox(self)
        self.use_inpaint_button.setText(_("Seamless"))
        self.use_inpaint_button.setToolTip(_("Generate content which blends into the surroundings"))

        self.use_prompt_focus_button = QCheckBox(self)
        self.use_prompt_focus_button.setText(_("Focus"))
        self.use_prompt_focus_button.setToolTip(
            _(
                "Use the text prompt to describe the selected region rather than the context area / Use only one regional prompt"
            )
        )

        self.edit_mode_switch = QCheckBox(self)
        self.edit_mode_switch.setText(_("Edit"))
        self.edit_mode_switch.setToolTip(_("Edit canvas with text instructions"))

        self.fill_mode_combo = QComboBox(self)
        fill_icon = theme.icon("fill")
        self.fill_mode_combo.addItem(theme.icon("fill-empty"), _("None"), FillMode.none)
        self.fill_mode_combo.addItem(fill_icon, _("Neutral"), FillMode.neutral)
        self.fill_mode_combo.addItem(fill_icon, _("Blur"), FillMode.blur)
        self.fill_mode_combo.addItem(fill_icon, _("Border"), FillMode.border)
        self.fill_mode_combo.addItem(fill_icon, _("Inpaint"), FillMode.inpaint)
        self.fill_mode_combo.setStyleSheet(theme.flat_combo_stylesheet)
        self.fill_mode_combo.setToolTip(_("Pre-fill the selected region before diffusion"))

        def ctx_icon(name):
            return theme.icon(f"context-{name}")

        self.context_combo = QComboBox(self)
        self.context_combo.addItem(
            ctx_icon("automatic"), _("Automatic Context"), InpaintContext.automatic
        )
        self.context_combo.addItem(
            ctx_icon("mask"), _("Selection Bounds"), InpaintContext.mask_bounds
        )
        self.context_combo.addItem(
            ctx_icon("image"), _("Entire Image"), InpaintContext.entire_image
        )
        self.context_combo.setStyleSheet(theme.flat_combo_stylesheet)
        self.context_combo.setToolTip(
            _("Part of the image around the selection which is used as context.")
        )
        self.context_combo.setMinimumContentsLength(20)
        self.context_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.context_combo.currentIndexChanged.connect(self.set_context)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.use_inpaint_button)
        layout.addWidget(self.use_prompt_focus_button)
        layout.addWidget(self.edit_mode_switch)
        layout.addWidget(self.fill_mode_combo, 1)
        layout.addWidget(self.context_combo, 1)
        self.setLayout(layout)

    @property
    def model(self):
        return self._model

    @model.setter
    def model(self, model: DocumentModel):
        if self._model != model:
            Binding.disconnect_all(self._model_bindings)
            self._model = model
            self._model_bindings = [
                bind_combo(model.inpaint, "fill", self.fill_mode_combo),
                bind_toggle(model.inpaint, "use_inpaint", self.use_inpaint_button),
                bind_toggle(model.inpaint, "use_prompt_focus", self.use_prompt_focus_button),
                bind_toggle(model, "edit_mode", self.edit_mode_switch),
                model.style_changed.connect(self.update_widgets_enabled),
                model.strength_changed.connect(self.update_widgets_enabled),
                model.layers.changed.connect(self.update_context_layers),
                model.edit_mode_changed.connect(self.update_widgets_enabled),
            ]
            self.update_widgets_enabled()
            self.update_context_layers()
            self.update_context()

    def update_widgets_enabled(self):
        arch = self._model.arch
        self.fill_mode_combo.setEnabled(is_one(self.model.strength) and not self.model.is_editing)
        self.use_inpaint_button.setEnabled(arch.is_sdxl_like or arch.has_controlnet_inpaint)
        self.use_prompt_focus_button.setVisible(arch is Arch.sd15 or arch.is_sdxl_like)
        self.edit_mode_switch.setEnabled(self.model.can_toggle_edit)

    def update_context_layers(self):
        current = self.context_combo.currentData()
        with theme.SignalBlocker(self.context_combo):
            while self.context_combo.count() > 3:
                self.context_combo.removeItem(self.context_combo.count() - 1)
            icon = theme.icon("context-layer")
            for layer in self._model.layers.masks:
                self.context_combo.addItem(icon, f"{layer.name}", layer.id)
        current_index = self.context_combo.findData(current)
        if current_index >= 0:
            self.context_combo.setCurrentIndex(current_index)

    def update_context(self):
        if self._model.inpaint.context == InpaintContext.layer_bounds:
            i = self.context_combo.findData(self._model.inpaint.context_layer_id)
            self.context_combo.setCurrentIndex(i)
        else:
            i = self.context_combo.findData(self._model.inpaint.context)
            self.context_combo.setCurrentIndex(i)

    def set_context(self):
        data = self.context_combo.currentData()
        if isinstance(data, QUuid):
            self._model.inpaint.context = InpaintContext.layer_bounds
            self._model.inpaint.context_layer_id = data
        elif isinstance(data, InpaintContext):
            self._model.inpaint.context = data


class ProgressBar(QProgressBar):
    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._model = root.active_model
        self._model_bindings: list[QMetaObject.Connection] = []
        self._palette = self.palette()
        self.setMinimum(0)
        self.setMaximum(1000)
        self.setTextVisible(False)
        self.setFixedHeight(6)

    @property
    def model(self):
        return self._model

    @model.setter
    def model(self, model: DocumentModel):
        if self._model != model:
            Binding.disconnect_all(self._model_bindings)
            self._model = model
            self._model_bindings = [
                self._model.progress_changed.connect(self._update_progress),
                self._model.progress_kind_changed.connect(self._update_progress_kind),
            ]

    def _update_progress_kind(self):
        palette = self._palette
        if self._model.progress_kind is ProgressKind.upload:
            palette = self.palette()
            palette.setColor(QPalette.ColorRole.Highlight, QColor(theme.progress_alt))
        self.setPalette(palette)

    def _update_progress(self):
        if self._model.progress >= 0:
            self.setValue(int(self._model.progress * 1000))
        else:
            if self.value() >= 100:
                self.reset()
            self.setValue(min(99, self.value() + 2))


class GenerationWidget(QWidget):
    def __init__(self):
        super().__init__()
        self._model: DocumentModel = root.active_model
        self._model_bindings: list[QMetaObject.Connection | Binding] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 2, 2, 0)
        self.setLayout(layout)

        self.workspace_select = WorkspaceSelectWidget(self)
        self.style_select = StyleSelectWidget(self)

        style_layout = QHBoxLayout()
        style_layout.addWidget(self.workspace_select)
        style_layout.addWidget(self.style_select)
        layout.addLayout(style_layout)

        self.region_prompt = RegionPromptWidget(self)
        layout.addWidget(self.region_prompt)

        self.strength_slider = StrengthWidget()
        self.add_region_button = create_wide_tool_button("region-add", _("Add Region"), self)
        self.add_control_button = create_wide_tool_button(
            "control-add", _("Add Control Layer"), self
        )
        strength_layout = QHBoxLayout()
        strength_layout.addWidget(self.strength_slider.widget())
        strength_layout.addWidget(self.add_control_button)
        strength_layout.addWidget(self.add_region_button)
        layout.addLayout(strength_layout)

        self.custom_inpaint = CustomInpaintWidget(self)
        layout.addWidget(self.custom_inpaint)

        self.generate_button = GenerateButton(JobKind.diffusion, self)

        self.inpaint_mode_button = QToolButton(self)
        self.inpaint_mode_button.setArrowType(Qt.ArrowType.DownArrow)
        self.inpaint_mode_button.setFixedHeight(self.generate_button.minimumSizeHint().height() - 3)
        self.inpaint_mode_button.clicked.connect(self.show_inpaint_menu)
        self.generate_menu = self._create_generate_menu()
        self.inpaint_menu = self._create_inpaint_menu()
        self.refine_menu = self._create_refine_menu()
        self.refine_selection_menu = self._create_refine_selection_menu()
        self.generate_region_menu = self._create_generate_region_menu()
        self.refine_region_menu = self._create_refine_region_menu()
        self.edit_menu = self._create_edit_menu()

        self.region_mask_button = QToolButton(self)
        self.region_mask_button.setIcon(theme.icon("region-alpha"))
        self.region_mask_button.setCheckable(True)
        self.region_mask_button.setFixedHeight(self.generate_button.height() - 2)
        self.region_mask_button.setToolTip(
            _("Generate the active layer region only (use layer transparency as mask)")
        )

        generate_layout = QHBoxLayout()
        generate_layout.setSpacing(0)
        generate_layout.addWidget(self.generate_button)
        generate_layout.addWidget(self.inpaint_mode_button)
        generate_layout.addWidget(self.region_mask_button)

        self.queue_button = QueueButton(parent=self)
        self.queue_button.setFixedHeight(self.generate_button.height() - 2)

        actions_layout = QHBoxLayout()
        actions_layout.addLayout(generate_layout)
        actions_layout.addWidget(self.queue_button)
        layout.addLayout(actions_layout)

        self.progress_bar = ProgressBar(self)
        layout.addWidget(self.progress_bar)

        self.error_box = ErrorBox(self)
        layout.addWidget(self.error_box)

        self._history_stack = HistoryStack(self)
        self._history_stack.item_activated.connect(self.apply_result)
        layout.addWidget(self._history_stack)

        self.update_generate_options()

    @property
    def history(self) -> HistoryWidget:
        return self._history_stack.current

    @property
    def model(self):
        return self._model

    @model.setter
    def model(self, model: DocumentModel):
        if self._model != model:
            Binding.disconnect_all(self._model_bindings)
            self._model = model
            self._model_bindings = [
                bind(model, "workspace", self.workspace_select, "value", Bind.one_way),
                bind(model, "style", self.style_select, "value"),
                bind(model, "strength", self.strength_slider, "value"),
                bind(model, "error", self.error_box, "error", Bind.one_way),
                bind_toggle(model, "region_only", self.region_mask_button),
                model.inpaint.mode_changed.connect(self.update_generate_options),
                model.strength_changed.connect(self.update_generate_options),
                model.document.selection_bounds_changed.connect(self.update_generate_options),
                model.document.layers.active_changed.connect(self.update_generate_options),
                model.regions.active_changed.connect(self.update_generate_options),
                model.region_only_changed.connect(self.update_generate_options),
                model.style_changed.connect(self.update_generate_options),
                model.edit_mode_changed.connect(self.update_generate_options),
                self.add_control_button.clicked.connect(self.add_control),
                self.add_region_button.clicked.connect(self.add_region),
                self.region_prompt.activated.connect(model.generate),
                self.generate_button.clicked.connect(model.generate),
                self.generate_button.ctrl_clicked.connect(model.generate_replace),
            ]
            self.region_prompt.regions = model.active_regions
            self.custom_inpaint.model = model
            self.generate_button.model = model
            self.queue_button.model = model
            self.progress_bar.model = model
            self.strength_slider.model = model
            self._history_stack.model = model
            self.update_generate_options()

    def apply_result(self, item: QListWidgetItem):
        job_id, index = self.history.item_info(item)
        self.model.apply_generated_result(job_id, index)

    _inpaint_text: ClassVar[dict[InpaintMode, str]] = {
        InpaintMode.automatic: _("Default (Auto-detect)"),
        InpaintMode.fill: _("Fill"),
        InpaintMode.expand: _("Expand"),
        InpaintMode.add_object: _("Add Content"),
        InpaintMode.remove_object: _("Remove Content"),
        InpaintMode.replace_background: _("Replace Background"),
        InpaintMode.custom: _("Generate (Custom)"),
    }

    def _mk_action(self, mode: InpaintMode, text: str, icon: str, is_edit: bool | None = False):
        action = QAction(text, self)
        action.setIcon(theme.icon(icon))
        action.setIconVisibleInMenu(True)
        action.triggered.connect(lambda: self.change_inpaint_mode(mode, is_edit))
        return action

    def _create_generate_menu(self):
        menu = QMenu(self)
        menu.addAction(
            self._mk_action(InpaintMode.automatic, _("Generate"), "workspace-generation")
        )
        menu.addAction(self._mk_action(InpaintMode.automatic, _("Edit"), "edit", is_edit=True))
        return menu

    def _create_inpaint_menu(self):
        menu = QMenu(self)

        def add(mode: InpaintMode, text: str, icon: str, is_edit: bool | None = False):
            text = text or self._inpaint_text[mode]
            menu.addAction(self._mk_action(mode, text, icon, is_edit))

        add(InpaintMode.automatic, "", "inpaint-automatic")
        add(InpaintMode.fill, "", "inpaint-fill")
        add(InpaintMode.expand, "", "inpaint-expand")
        add(InpaintMode.add_object, "", "inpaint-add_object")
        add(InpaintMode.remove_object, "", "inpaint-remove_object")
        add(InpaintMode.replace_background, "", "inpaint-replace_background")
        add(InpaintMode.add_object, _("Edit"), "edit", is_edit=True)
        add(InpaintMode.custom, "", "inpaint-custom", is_edit=None)
        return menu

    def _create_generate_region_menu(self):
        menu = QMenu(self)
        menu.addAction(
            self._mk_action(InpaintMode.automatic, _("Generate Region"), "generate-region")
        )
        menu.addAction(
            self._mk_action(
                InpaintMode.custom, _("Generate Region (Custom)"), "inpaint-custom", is_edit=None
            )
        )
        return menu

    def _create_refine_menu(self):
        menu = QMenu(self)
        menu.addAction(self._mk_action(InpaintMode.automatic, _("Refine"), "refine"))
        menu.addAction(self._mk_action(InpaintMode.automatic, _("Edit"), "edit", is_edit=True))
        return menu

    def _create_refine_selection_menu(self):
        menu = QMenu(self)
        menu.addAction(self._mk_action(InpaintMode.automatic, _("Refine"), "refine"))
        menu.addAction(self._mk_action(InpaintMode.automatic, _("Edit"), "edit", is_edit=True))
        menu.addAction(
            self._mk_action(
                InpaintMode.custom, _("Refine (Custom)"), "inpaint-custom", is_edit=None
            )
        )
        return menu

    def _create_refine_region_menu(self):
        menu = QMenu(self)
        menu.addAction(self._mk_action(InpaintMode.automatic, _("Refine Region"), "refine-region"))
        menu.addAction(
            self._mk_action(InpaintMode.custom, _("Refine Region (Custom)"), "inpaint-custom")
        )
        return menu

    def _create_edit_menu(self):
        menu = QMenu(self)
        menu.addAction(self._mk_action(InpaintMode.automatic, _("Edit"), "edit"))
        menu.addAction(self._mk_action(InpaintMode.custom, _("Edit (Custom)"), "inpaint-custom"))
        return menu

    def show_inpaint_menu(self):
        width = self.generate_button.width() + self.inpaint_mode_button.width()
        pos = QPoint(0, self.generate_button.height())
        if not self.model.edit_mode and self.model.arch.is_edit:
            menu = self.edit_menu
        elif is_one(self.model.strength):
            if self.model.region_only:
                menu = self.generate_region_menu
            elif self.model.document.selection_bounds:
                menu = self.inpaint_menu
                menu.actions()[-2].setEnabled(self.model.can_edit)
            else:
                menu = self.generate_menu
        else:
            if self.model.region_only:
                menu = self.refine_region_menu
            elif self.model.document.selection_bounds:
                menu = self.refine_selection_menu
                menu.actions()[1].setEnabled(self.model.can_edit)
            else:
                menu = self.refine_menu
                menu.actions()[1].setEnabled(self.model.can_edit)

        menu.setFixedWidth(width)
        menu.exec(self.generate_button.mapToGlobal(pos))

    def change_inpaint_mode(self, mode: InpaintMode, is_edit: bool | None):
        self.model.inpaint.mode = mode
        if is_edit is not None:
            self.model.edit_mode = is_edit

    def toggle_region_only(self, checked: bool):
        self.model.region_only = checked

    def add_region(self):
        self.model.active_regions.create_region_group()

    def add_control(self):
        self.model.active_regions.add_control()

    def update_generate_options(self):
        if not self.model.has_document:
            return

        regions = self.model.active_regions
        self.region_prompt.regions = regions

        has_regions = len(regions) > 0
        has_active_region = regions.is_linked(self.model.layers.active)
        is_region_only = has_regions and has_active_region and self.model.region_only
        is_edit = self.model.is_editing
        self.region_mask_button.setVisible(has_regions)
        self.region_mask_button.setEnabled(has_active_region)
        self.region_mask_button.setIcon(_region_mask_button_icons[is_region_only])

        if self.model.document.selection_bounds is None and not is_region_only:
            self.inpaint_mode_button.setVisible(self.model.can_toggle_edit)
            self.custom_inpaint.setVisible(False)
            if is_edit:
                icon = "edit"
                text = _("Edit")
            elif is_one(self.model.strength):
                icon = "workspace-generation"
                text = _("Generate")
            else:
                icon = "refine"
                text = _("Refine")
        else:
            self.inpaint_mode_button.setVisible(True)
            self.custom_inpaint.setVisible(self.model.inpaint.mode is InpaintMode.custom)
            mode = self.model.resolve_inpaint_mode()
            text = _("Generate")
            if is_edit:
                text = _("Edit")
            elif self.model.strength < 1:
                text = _("Refine")
            if is_region_only:
                text += " " + _("Region")
            if mode is InpaintMode.custom:
                text += " " + _("(Custom)")
            if is_one(self.model.strength) and not is_edit:
                if mode is InpaintMode.custom:
                    icon = "inpaint-custom"
                elif is_region_only:
                    icon = "generate-region"
                else:
                    icon = f"inpaint-{mode.name}"
                    text = self._inpaint_text[mode]
            elif not is_edit:
                if mode is InpaintMode.custom:
                    icon = "inpaint-custom"
                elif is_region_only:
                    icon = "refine-region"
                else:
                    icon = "refine"
            else:
                if mode is InpaintMode.custom:
                    icon = "inpaint-custom"
                else:
                    icon = "edit"

        self.generate_button.operation = text
        self.generate_button.setIcon(theme.icon(icon))


_region_mask_button_icons = {
    True: theme.icon("region-alpha-active"),
    False: theme.icon("region-alpha"),
}
